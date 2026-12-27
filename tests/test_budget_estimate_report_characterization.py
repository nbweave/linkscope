# -*- coding: utf-8 -*-
"""Compacted characterization tests for linkscope.budget.units.estimate_report.

Pins public observable behavior, branch boundaries, and calculations without
duplicating production algorithms or internal implementation details.
"""

from __future__ import annotations

import pytest

from linkscope.budget.units import (
    DOCUMENT_PER_ROW,
    VENDOR_PER_ROW,
    CallLine,
    Plan,
    RowLimits,
    estimate_report,
)


@pytest.mark.parametrize(
    "plan_input, n, mode, expected_calls, expected_units, expected_floor",
    [
        ("Lite", 3, "vendor", 26, 4_660, 1_300),
        ("Standard", 3, "vendor", 26, 8_860, 1_300),
        ("Standard", 3, "document", 26, 4_180, 1_300),
        ("Standard", 6, "vendor", 44, 10_810, 2_200),
        ("Advanced", 5, "vendor", 38, 11_660, 1_900),
        ("Enterprise", 6, "vendor", 44, 16_060, 2_200),
        (Plan("Custom", 500_000, 300), 4, "vendor", 32, 9_760, 1_600),
    ],
)
def test_representative_matrix_and_plan_handling(
    plan_input: str | Plan,
    n: int,
    mode: str,
    expected_calls: int,
    expected_units: int,
    expected_floor: int,
) -> None:
    b = estimate_report(n, plan_input, field_cost_mode=mode)
    assert b.n_competitors == n
    assert b.n_domains == n + 1
    assert b.calls == expected_calls
    assert b.calls_expected == expected_calls
    assert b.units_model == expected_units
    assert b.units_floor == expected_floor


@pytest.mark.parametrize(
    "alias, resolved_name",
    [
        ("  lite\n", "Lite"),
        ("STANDARD", "Standard"),
        ("advanced\t", "Advanced"),
        ("enterprise", "Enterprise"),
    ],
)
def test_plan_alias_normalization(alias: str, resolved_name: str) -> None:
    assert estimate_report(3, alias).plan == resolved_name


def test_vendor_vs_document_endpoint_pricing() -> None:
    vendor_b = estimate_report(3, "Enterprise", field_cost_mode="vendor")
    doc_b = estimate_report(3, "Enterprise", field_cost_mode="document")
    vendor_map = {line.endpoint: line for line in vendor_b.breakdown}
    doc_map = {line.endpoint: line for line in doc_b.breakdown}

    for ep in ["domain-rating", "backlinks-stats", "metrics", "top-pages", "all-backlinks-dofollow"]:
        assert vendor_map[ep].per_row_cost == VENDOR_PER_ROW[ep]
        assert doc_map[ep].per_row_cost == DOCUMENT_PER_ROW[ep]
    assert vendor_map["organic-competitors"].per_row_cost == 13
    assert doc_map["organic-competitors"].per_row_cost == 4
    assert vendor_map["organic-keywords"].per_row_cost == 24
    assert doc_map["organic-keywords"].per_row_cost == 6


def test_classification_pagination_and_aggregate_replacement() -> None:
    # Standard: cap=250. 600 donors -> 2 full pages (250*10=2500) + 1 rem (100*10=1000) = 6000/domain.
    b = estimate_report(3, "Standard", RowLimits(classification_donors=600), classification_fields=10)
    assert b.classification_calls == 12  # 3 pages * 4 domains
    assert b.classification_units == 24_000  # 6000 * 4 domains
    assert b.classification_donors == 600
    assert b.classification_fields == 10
    class_line = [L for L in b.breakdown if L.endpoint == "all-backlinks-classification"][0]
    assert class_line.n_calls == 12
    assert class_line.rows == 250
    assert class_line.units_total == 24_000.0  # Aggregate units replacement

    # Exact cap boundary (250 donors -> 1 page per domain = 4 calls)
    b_exact = estimate_report(3, "Standard", RowLimits(classification_donors=250), classification_fields=10)
    assert b_exact.classification_calls == 4
    assert b_exact.classification_units == 10_000

    # Enterprise unlimited (1000 donors -> 1 page of 1000 rows per domain = 4 calls)
    b_ent = estimate_report(3, "Enterprise", RowLimits(classification_donors=1000), classification_fields=10)
    assert b_ent.classification_calls == 4
    assert b_ent.classification_units == 40_000


def test_classification_cost_override_and_zero_cost() -> None:
    # Explicit per-row cost override
    b = estimate_report(
        3, "Standard", RowLimits(classification_donors=100),
        classification_fields=10, classification_per_row_cost=5,
    )
    assert b.classification_units == 2_000  # 100 * 5 * 4 domains

    # Zero fields or zero cost disables classification
    b_zero = estimate_report(
        3, "Standard", RowLimits(classification_donors=100),
        classification_fields=0,
    )
    assert b_zero.classification_calls == 0
    assert b_zero.classification_units == 0
    assert not any(L.endpoint == "all-backlinks-classification" for L in b_zero.breakdown)


def test_classification_small_donor_base_cost() -> None:
    # 2 donors * 10 cost = 20 -> clamped to BASE_COST (50) per domain -> 200 total
    b = estimate_report(3, "Standard", RowLimits(classification_donors=2), classification_fields=10)
    assert b.classification_units == 200


def test_dofollow_inactive_merge_fallback_and_exclusion() -> None:
    # Excluded explicitly
    b_no_dof = estimate_report(3, "Standard", include_dofollow_sample=False)
    assert b_no_dof.calls == 22
    assert not any(L.endpoint == "all-backlinks-dofollow" for L in b_no_dof.breakdown)

    # Inactive merge: merge=True but donors=0 -> dofollow retained
    b_merge_inactive = estimate_report(
        3, "Standard", RowLimits(classification_donors=0),
        merge_dofollow_into_classification=True,
    )
    assert any(L.endpoint == "all-backlinks-dofollow" for L in b_merge_inactive.breakdown)

    # Active merge: merge=True and donors>0 -> dofollow skipped
    b_merge_active = estimate_report(
        3, "Standard", RowLimits(classification_donors=100),
        merge_dofollow_into_classification=True,
    )
    assert not any(L.endpoint == "all-backlinks-dofollow" for L in b_merge_active.breakdown)


def test_anchors_inclusion_and_call_line() -> None:
    b = estimate_report(3, "Standard", include_anchors=True)
    assert b.calls == 27
    anchor_lines = [L for L in b.breakdown if L.endpoint == "anchors"]
    assert len(anchor_lines) == 1
    assert anchor_lines[0] == CallLine("anchors", 1, 250, 1, 250, 250.0, per_domain=False)


def test_homepage_ur_fractional_accounting() -> None:
    # True (1.0): 4 guaranteed extra calls
    b_true = estimate_report(3, "Standard", assume_extra_homepage_ur=True)
    assert b_true.calls == 30
    assert b_true.calls_expected == 30.0
    assert b_true.calls_max == 30
    assert b_true.extra_homepage_ur_expected == 4.0
    assert any(L.endpoint == "url-rating-history" for L in b_true.breakdown)

    # Fractional 0.33: guaranteed unchanged (26), expected has fractional extra calls, max=30
    b_frac = estimate_report(3, "Standard", assume_extra_homepage_ur=0.33)
    assert b_frac.calls == 26
    assert b_frac.calls_expected == pytest.approx(26 + 4 * 0.33)
    assert b_frac.calls_max == 30
    assert b_frac.extra_homepage_ur_expected == pytest.approx(1.32)


@pytest.mark.parametrize(
    "plan, limits, include_anchors, paginate, expected_capped",
    [
        ("Lite", RowLimits(top_pages=101, organic_keywords=50, organic_competitors=10, dofollow_backlinks=50), False, True, True),
        ("Standard", RowLimits(organic_keywords=251, top_pages=50, organic_competitors=10, dofollow_backlinks=50), False, True, True),
        ("Advanced", RowLimits(top_pages=501, organic_keywords=50, organic_competitors=10, dofollow_backlinks=50), False, True, True),
        ("Standard", RowLimits(dofollow_backlinks=251, top_pages=50, organic_keywords=50, organic_competitors=10), False, True, True),
        ("Standard", RowLimits(anchors=300, top_pages=50, organic_keywords=50, organic_competitors=10, dofollow_backlinks=50), True, True, True),
        ("Standard", RowLimits(anchors=300, top_pages=50, organic_keywords=50, organic_competitors=10, dofollow_backlinks=50), False, True, False),
        ("Standard", RowLimits(classification_donors=300, top_pages=50, organic_keywords=50, organic_competitors=10, dofollow_backlinks=50), False, False, True),
        ("Standard", RowLimits(classification_donors=300, top_pages=50, organic_keywords=50, organic_competitors=10, dofollow_backlinks=50), False, True, False),
        ("Enterprise", RowLimits(top_pages=1000, organic_keywords=1000, dofollow_backlinks=1000), True, True, False),
    ],
)
def test_rows_capped_per_field_and_conditionals(
    plan: str,
    limits: RowLimits,
    include_anchors: bool,
    paginate: bool,
    expected_capped: bool,
) -> None:
    b = estimate_report(
        3, plan, limits,
        include_anchors=include_anchors,
        paginate_classification=paginate,
    )
    assert b.rows_capped is expected_capped


@pytest.mark.parametrize("reports", [0, 10, 176])
def test_monthly_scaling_and_uncertainty_floor_dominance(reports: int) -> None:
    b = estimate_report(3, "Standard", monthly_reports=reports)
    assert b.monthly_reports == reports
    assert b.monthly_floor == b.units_floor * reports
    assert b.monthly_model == b.units_model * reports
    assert b.monthly_uncertain_low == b.units_uncertain_low * reports
    assert b.monthly_uncertain_high == b.units_uncertain_high * reports

    # Floor dominance: when model * 0.5 < floor, uncertain_low clamps to units_floor
    low_cost_b = estimate_report(3, "Lite", RowLimits(top_pages=1, organic_keywords=1, dofollow_backlinks=1))
    assert low_cost_b.units_uncertain_low == low_cost_b.units_floor
    assert low_cost_b.units_uncertain_high == int(round(low_cost_b.units_model * 1.5))


@pytest.mark.parametrize(
    "kwargs, exc_match",
    [
        ({"n_competitors": 2}, "must be 3..6"),
        ({"n_competitors": 7}, "must be 3..6"),
        ({"n_competitors": True}, "must be an int"),
        ({"monthly_reports": -1}, "monthly_reports must be >= 0"),
        ({"classification_fields": -1}, "classification_fields must be >= 0"),
        ({"assume_extra_homepage_ur": 1.5}, "must be bool or a fraction"),
        ({"plan": "unknown_tier"}, "unknown plan"),
        ({"field_cost_mode": "invalid_mode"}, "field_cost_mode must be 'vendor' or 'document'"),
    ],
)
def test_validation_errors(kwargs: dict, exc_match: str) -> None:
    default_args = {"n_competitors": 3}
    default_args.update(kwargs)
    with pytest.raises(ValueError, match=exc_match):
        estimate_report(**default_args)


def test_validation_precedence_compact() -> None:
    # N error precedes negative monthly_reports
    with pytest.raises(ValueError, match="must be 3..6"):
        estimate_report(2, monthly_reports=-1)

    # monthly_reports error precedes negative classification_fields
    with pytest.raises(ValueError, match="monthly_reports must be >= 0"):
        estimate_report(3, monthly_reports=-1, classification_fields=-1)

    # classification_fields error precedes unknown plan
    with pytest.raises(ValueError, match="classification_fields must be >= 0"):
        estimate_report(3, classification_fields=-1, plan="bogus")


@pytest.mark.parametrize("field_name", [
    "top_pages", "organic_keywords", "organic_competitors",
    "dofollow_backlinks", "url_rating_history", "anchors",
])
def test_negative_row_limits_validation(field_name: str) -> None:
    with pytest.raises(ValueError):
        estimate_report(3, row_limits=RowLimits(**{field_name: -1}))


def test_breakdown_endpoint_order_and_serialization() -> None:
    # 1. Exact baseline breakdown tuple for Standard N=3
    b = estimate_report(3, "Standard")
    assert [L.endpoint for L in b.breakdown] == [
        "domain-rating", "backlinks-stats", "backlinks-stats-year",
        "metrics", "top-pages", "all-backlinks-dofollow",
        "organic-competitors", "organic-keywords",
    ]

    # 2. All 11 endpoints active in exact deterministic order
    b_all = estimate_report(
        3, "Standard",
        row_limits=RowLimits(classification_donors=100),
        include_anchors=True,
        assume_extra_homepage_ur=True,
    )
    assert [L.endpoint for L in b_all.breakdown] == [
        "domain-rating", "backlinks-stats", "backlinks-stats-year",
        "metrics", "top-pages", "all-backlinks-dofollow",
        "organic-competitors", "organic-keywords", "anchors",
        "all-backlinks-classification", "url-rating-history",
    ]

    # 3. ReportBudget.as_dict() serialization contract (15 keys)
    d = b.as_dict()
    assert len(d) == 15
    assert d["n_competitors"] == 3
    assert d["n_domains"] == 4
    assert d["plan"] == "Standard"
    assert d["calls"] == 26
    assert d["units_model"] == 8_860
    assert d["monthly_model"] == 8_860 * 100
