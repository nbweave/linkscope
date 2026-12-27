# -*- coding: utf-8 -*-
"""Budget model vs baseline budget specification and static reference table.

The model is not fitted to the document. Tests lock both the executable
numbers and every documented divergence.
"""

from __future__ import annotations

from datetime import date

import pytest

from linkscope.budget.units import (
    BASE_COST,
    DEFAULT_DEPT_DAILY_UNITS,
    DOC_CLASSIFICATION_PLUS_BASE,
    DOC_N3_MONTHLY_ESTIMATE,
    DOC_N3_MONTHLY_FLOOR,
    DOC_N3_MONTHLY_UPPER,
    DOC_N3_UNITS_ESTIMATE,
    DOC_N3_UNITS_FLOOR,
    DOC_N3_UNITS_UPPER,
    MEASURED_MONTHLY_UNITS,
    MEASURED_USAGE_ON_2026_08_17,
    MIN_COMPETITORS,
    MAX_COMPETITORS,
    PLANS,
    UNCERTAINTY,
    RowLimits,
    appendix_b_narrow_estimate,
    days_until_reset,
    document_divergences,
    estimate_collect_upper_units,
    estimate_report,
    n_domains,
    preflight_may_start,
    preflight_sensitivity,
    unit_cost,
)


def test_unit_rule_is_max_of_base_and_field_times_rows() -> None:
    assert unit_cost(1, 1) == 50
    assert unit_cost(10, 1) == 50
    assert unit_cost(50, 1) == 50
    assert unit_cost(51, 1) == 51
    assert unit_cost(250, 1) == 250
    assert unit_cost(250, 6) == 1_500
    assert unit_cost(250, 24) == 6_000
    assert unit_cost(20, 13) == 260
    assert unit_cost(0, 10) == 0
    with pytest.raises(ValueError):
        unit_cost(-1, 1)
    with pytest.raises(ValueError):
        unit_cost(1, -1)


def test_n_is_not_hardcoded_as_three() -> None:
    for n in range(MIN_COMPETITORS, MAX_COMPETITORS + 1):
        assert n_domains(n) == n + 1
        budget = estimate_report(n, "Standard")
        assert budget.n_competitors == n
        assert budget.n_domains == n + 1
        assert budget.calls == 6 * (n + 1) + 2
    assert estimate_report(6).calls != estimate_report(3).calls * 2
    with pytest.raises(ValueError):
        estimate_report(2)
    with pytest.raises(ValueError):
        estimate_report(7)
    with pytest.raises(ValueError):
        estimate_report(True)  # type: ignore[arg-type]


def test_n3_standard_call_count_is_26() -> None:
    b = estimate_report(3, "Standard")
    assert b.calls == 26
    assert b.calls_expected == 26
    assert b.calls_max == 30  # script can still fire url-rating-history
    assert b.units_floor == 26 * BASE_COST == DOC_N3_UNITS_FLOOR
    assert b.monthly_floor == DOC_N3_MONTHLY_FLOOR


def test_n6_standard_call_count_is_44() -> None:
    b = estimate_report(6, "Standard")
    assert b.n_domains == 7
    assert b.calls == 44
    assert b.units_floor == 44 * BASE_COST == 2_200
    assert b.monthly_floor == 2_200 * 100 == 220_000


def test_document_mode_reproduces_4180_and_not_2330() -> None:
    b = estimate_report(3, "Standard", field_cost_mode="document")
    assert b.units_model == DOC_N3_UNITS_UPPER
    assert b.monthly_model == DOC_N3_MONTHLY_UPPER
    assert b.units_model != DOC_N3_UNITS_ESTIMATE
    assert appendix_b_narrow_estimate(3) == DOC_N3_UNITS_ESTIMATE
    assert appendix_b_narrow_estimate(6) == 7 * 4 * 50 + 250 * 5 + 80 + 200 == 2_930


def test_vendor_mode_is_8860_not_the_document_upper_bound() -> None:
    b = estimate_report(3, "Standard", field_cost_mode="vendor")
    # 4 domains * (4*50 + 200 + 250) + 13*20 + 24*250
    assert b.units_model == 8_860
    assert b.monthly_model == 8_860 * 100 == 886_000
    assert b.units_model != DOC_N3_UNITS_UPPER
    assert b.units_model != DOC_N3_UNITS_ESTIMATE
    assert b.units_uncertain_low == max(
        b.units_floor, round(8_860 * (1 - UNCERTAINTY))
    )
    assert b.units_uncertain_high == round(8_860 * (1 + UNCERTAINTY))
    assert b.units_uncertain_low == 4_430
    assert b.units_uncertain_high == 13_290


def test_n6_vendor_and_document_units() -> None:
    vendor = estimate_report(6, "Standard", field_cost_mode="vendor")
    document = estimate_report(6, "Standard", field_cost_mode="document")
    assert vendor.units_model == 7 * 650 + 260 + 6_000 == 10_810
    assert document.units_model == 7 * 650 + 80 + 1_500 == 6_130
    assert vendor.monthly_model == 10_810 * 100
    assert document.monthly_model == 6_130 * 100


def test_plan_row_cap_changes_multi_row_endpoints() -> None:
    lite = estimate_report(3, "Lite", field_cost_mode="document")
    advanced = estimate_report(3, "Advanced", field_cost_mode="document")
    enterprise = estimate_report(3, "Enterprise", field_cost_mode="document")
    standard = estimate_report(3, "Standard", field_cost_mode="document")
    # Lite: keywords 100*6, dofollow 100*1
    assert lite.row_cap == 100
    assert lite.units_model == 4 * (200 + 200 + 100) + 80 + 600 == 2_680
    # Standard keeps keywords at 250, dofollow capped 250
    assert standard.units_model == 4_180
    # Advanced: script still asks 1000 dofollow, cap 500
    assert advanced.row_cap == 500
    assert advanced.units_model == 4 * (200 + 200 + 500) + 80 + 1_500 == 5_180
    # Enterprise: dofollow 1000
    assert enterprise.row_cap is None
    assert enterprise.units_model == 4 * (200 + 200 + 1_000) + 80 + 1_500 == 7_180
    assert lite.rows_capped is True
    assert enterprise.rows_capped is False


def test_homepage_ur_extra_is_conditional() -> None:
    none = estimate_report(3, assume_extra_homepage_ur=False)
    all_of_them = estimate_report(3, assume_extra_homepage_ur=True)
    half = estimate_report(3, assume_extra_homepage_ur=0.5)
    assert none.calls == 26
    assert none.extra_homepage_ur_expected == 0
    assert all_of_them.calls == 30
    assert all_of_them.calls_expected == 30
    assert all_of_them.units_floor == 1_500
    assert all_of_them.units_model == none.units_model + 4 * 50
    assert half.calls == 26
    assert half.calls_expected == 28
    assert half.calls_max == 30
    assert half.extra_homepage_ur_expected == 2.0
    assert half.units_model == none.units_model + 2 * 50
    with pytest.raises(ValueError):
        estimate_report(3, assume_extra_homepage_ur=1.5)


def test_mvp_classification_is_zero_and_depth_is_a_parameter() -> None:
    mvp = estimate_report(3)
    assert mvp.classification_donors == 0
    assert mvp.classification_calls == 0
    assert mvp.classification_units == 0
    deep = estimate_report(
        3,
        row_limits=RowLimits(classification_donors=1_000),
        classification_fields=30,
    )
    assert deep.classification_units == 1_000 * 30 * 4 == 120_000
    assert deep.classification_calls == 4 * 4 == 16  # Standard pages of 250
    assert deep.calls == 26 + 16
    assert deep.units_model == mvp.units_model + 120_000


def test_document_classification_plus_2330_diverges_from_model() -> None:
    for (donors, fields), (class_u, plus, _reports) in DOC_CLASSIFICATION_PLUS_BASE.items():
        b = estimate_report(
            3,
            row_limits=RowLimits(classification_donors=donors),
            classification_fields=fields,
            field_cost_mode="vendor",
        )
        assert b.classification_units == class_u
        assert plus == class_u + DOC_N3_UNITS_ESTIMATE
        assert b.units_model == 8_860 + class_u
        assert b.units_model != plus


def test_classification_without_pagination_is_capped_on_standard() -> None:
    b = estimate_report(
        3,
        row_limits=RowLimits(classification_donors=1_000),
        classification_fields=10,
        paginate_classification=False,
    )
    assert b.classification_units == 250 * 10 * 4 == 10_000
    assert b.classification_calls == 4
    assert b.rows_capped is True


def test_n6_classification_uses_seven_domains() -> None:
    b = estimate_report(
        6,
        row_limits=RowLimits(classification_donors=250),
        classification_fields=10,
        field_cost_mode="document",
    )
    assert b.classification_units == 250 * 10 * 7 == 17_500
    assert b.n_domains == 7


def test_merge_dofollow_into_classification_drops_one_call_per_domain() -> None:
    plain = estimate_report(
        3,
        row_limits=RowLimits(classification_donors=250),
        classification_fields=10,
    )
    merged = estimate_report(
        3,
        row_limits=RowLimits(classification_donors=250),
        classification_fields=10,
        merge_dofollow_into_classification=True,
    )
    assert merged.calls == plain.calls - 4
    # lose the 250-unit dofollow sample on each of 4 domains
    assert merged.units_model == plain.units_model - 4 * 250


def test_include_anchors_adds_one_call() -> None:
    b = estimate_report(3, include_anchors=True, field_cost_mode="document")
    assert b.calls == 27
    assert b.units_model == 4_180 + 250


def test_days_until_reset_uses_the_14th() -> None:
    assert days_until_reset(date(2026, 8, 17), 14) == 28
    assert days_until_reset(date(2026, 8, 14), 14) == 31
    assert days_until_reset(date(2026, 9, 13), 14) == 1
    assert days_until_reset(date(2026, 9, 14), 14) == 30
    assert days_until_reset(date(2026, 1, 31), 14) == 14
    assert days_until_reset(date(2028, 2, 14), 14) == 29  # leap
    with pytest.raises(ValueError):
        days_until_reset(date(2026, 8, 17), 0)


def test_preflight_required_keys_and_midcycle_single_report() -> None:
    # limit minus measured usage on 17.08; remaining is implied, not a second measurement
    balance = MEASURED_MONTHLY_UNITS - MEASURED_USAGE_ON_2026_08_17
    today = date(2026, 8, 17)
    result = preflight_may_start(
        balance,
        today,
        14,
        3,
        DEFAULT_DEPT_DAILY_UNITS,
        2_330,
    )
    payload = result.as_dict()
    assert set(payload) == {"allowed", "reason", "remaining_after_dept", "needed"}
    assert result.days_left == 28
    assert result.dept_reserved == 5_000 * 28 == 140_000
    assert result.remaining_after_dept == balance - 140_000 == 240_000
    assert result.needed == 2_330
    assert result.allowed is True
    assert result.reason == "ok"


def test_preflight_denies_when_reservation_eats_the_balance() -> None:
    result = preflight_may_start(
        10_000,
        date(2026, 8, 17),
        14,
        3,
        5_750,
        2_330,
    )
    assert result.allowed is False
    assert result.reason == "dept_reservation_exceeds_balance"
    assert result.remaining_after_dept < 0
    tight = preflight_may_start(
        163_000,
        date(2026, 8, 17),
        14,
        3,
        5_750,
        2_330,
    )
    assert tight.remaining_after_dept == 2_000
    assert tight.allowed is False
    assert tight.reason == "insufficient_after_dept"


def test_preflight_computes_needed_from_the_model_when_omitted() -> None:
    result = preflight_may_start(
        400_000,
        date(2026, 9, 13),
        n_competitors=6,
        dept_daily_use=0,
        field_cost_mode="vendor",
    )
    assert result.needed == 10_810
    high = preflight_may_start(
        400_000,
        date(2026, 9, 13),
        n_competitors=6,
        dept_daily_use=0,
        field_cost_mode="vendor",
        reserve="high",
    )
    assert high.needed == round(10_810 * 1.5)


@pytest.mark.parametrize(
    ("n_competitors", "explicit_upper", "auto_upper"),
    [
        (3, 6_650, 6_910),
        (4, 8_100, 8_360),
        (5, 9_550, 9_810),
        (6, 11_000, 11_260),
    ],
)
def test_executable_collector_upper_bound(
    n_competitors: int,
    explicit_upper: int,
    auto_upper: int,
) -> None:
    assert (
        estimate_collect_upper_units(n_competitors, auto_selection=False)
        == explicit_upper
    )
    assert estimate_collect_upper_units(n_competitors) == auto_upper


def test_collector_upper_bound_mirrors_fixed_sample_and_field_invariants() -> None:
    default = estimate_collect_upper_units(3, auto_selection=False)
    assert (
        estimate_collect_upper_units(
            3,
            backlink_sample_limit=0,
            auto_selection=False,
        )
        == default
    )
    assert (
        estimate_collect_upper_units(
            3,
            backlink_sample_limit=-1,
            classification_fields=0,
            auto_selection=False,
        )
        == default
    )


@pytest.mark.parametrize(
    ("kwargs", "cap"),
    (
        ({"backlink_sample_limit": 101}, 100),
        ({"top_pages_limit": 26}, 25),
        ({"organic_keywords_limit": 26}, 25),
    ),
)
def test_estimate_collect_upper_units_rejects_over_cap_depth(
    kwargs: dict[str, int],
    cap: int,
) -> None:
    with pytest.raises(ValueError, match=str(cap)):
        estimate_collect_upper_units(3, auto_selection=False, **kwargs)


@pytest.mark.parametrize(
    "kwargs",
    (
        {"backlink_sample_limit": 99.5},
        {"top_pages_limit": 24.5},
        {"organic_keywords_limit": 24.5},
    ),
)
def test_estimate_collect_upper_units_rejects_fractional_depth(
    kwargs: dict[str, float],
) -> None:
    with pytest.raises(ValueError, match="must be an integer"):
        estimate_collect_upper_units(3, auto_selection=False, **kwargs)



def test_sensitivity_does_not_flip_on_base_collection_at_17_08_snapshot() -> None:
    balance = MEASURED_MONTHLY_UNITS - MEASURED_USAGE_ON_2026_08_17
    today = date(2026, 8, 17)
    base = preflight_sensitivity(
        balance, today, 14, 3, DEFAULT_DEPT_DAILY_UNITS, 8_860
    )
    assert [row.result.allowed for row in base.rows] == [True, True, True]
    assert base.flips is False
    daily_eight = preflight_sensitivity(
        balance, today, 14, 3, DEFAULT_DEPT_DAILY_UNITS, 12 * 8_860
    )
    assert [row.result.allowed for row in daily_eight.rows] == [True, True, False]
    assert daily_eight.flips is True
    classified = preflight_sensitivity(
        balance, today, 14, 3, DEFAULT_DEPT_DAILY_UNITS, 122_330
    )
    assert [row.result.allowed for row in classified.rows] == [True, True, False]
    assert classified.flips is True


def test_sensitivity_flips_late_in_the_cycle() -> None:
    # Four days left, 40 000 on the counter: 2x department use overdraws.
    late = preflight_sensitivity(
        40_000,
        date(2026, 9, 10),
        14,
        3,
        DEFAULT_DEPT_DAILY_UNITS,
        8_860,
    )
    assert late.rows[0].result.days_left == 4
    assert [row.result.allowed for row in late.rows] == [True, True, False]
    assert late.flips is True


def test_default_dept_daily_use_is_generic_placeholder() -> None:
    assert DEFAULT_DEPT_DAILY_UNITS == 5_000
    doc = __import__("linkscope.budget.units", fromlist=["DEFAULT_DEPT_DAILY_UNITS"])
    text = open(doc.__file__, encoding="utf-8").read()
    assert "not a live measurement" in text
    assert "DEFAULT_DEPT_DAILY_UNITS" in text
    # The 5750 figure does not fit the model without an override.
    silent = preflight_may_start(10_000, date(2026, 8, 17), 14, 3, report_units=2_330)
    assert silent.dept_daily_use == 0
    assert silent.dept_reserved == 0
    assert silent.allowed is True


def test_every_document_divergence_is_listed() -> None:
    rows = document_divergences()
    disagree = [r for r in rows if r.document_value != r.model_value]
    # The 2 330 estimate, the 4 180 "upper" bound vs vendor, monthly
    # totals, leftover after base, N=6, plus-base 2 330, donor-fit
    # leftover, DataForSEO domains, billing cycle.
    refs = {r.document_ref for r in disagree}
    assert "2.1 our estimate" in refs
    assert "2.1 upper bound" in refs
    assert "2.1 monthly at 2 330" in refs
    assert "2.1 N=6 is absent" in refs
    assert "2.2 1000 x 30 plus base 2 330" in refs
    assert "3 Advanced leftover after base 2 330" in refs
    assert "cycle" in refs
    # classification units themselves match; leftover after 2 330 does not
    match_class = [
        r
        for r in rows
        if r.document_ref.startswith("2.2")
        and r.document_ref.endswith("classification units")
    ]
    assert match_class
    assert all(r.document_value == r.model_value for r in match_class)
    assert DOC_N3_MONTHLY_ESTIMATE == 2_330 * 100
    assert disagree, "expected documented disagreements, not a silent match"


def test_plans_match_published_limits() -> None:
    assert PLANS["Lite"].monthly_units == 100_000
    assert PLANS["Standard"].monthly_units == 400_000
    assert PLANS["Advanced"].monthly_units == 1_000_000
    assert PLANS["Enterprise"].monthly_units == 2_000_000
    assert PLANS["Lite"].row_cap == 100
    assert PLANS["Standard"].row_cap == 250
    assert PLANS["Advanced"].row_cap == 500
    assert PLANS["Enterprise"].row_cap is None


def test_unknown_plan_and_mode_raise() -> None:
    with pytest.raises(ValueError):
        estimate_report(3, "Gold")
    with pytest.raises(ValueError):
        estimate_report(3, field_cost_mode="guess")


def test_as_dict_and_breakdown_cover_the_six_script_calls() -> None:
    b = estimate_report(3, field_cost_mode="document")
    names = {line.endpoint for line in b.breakdown}
    assert {
        "domain-rating",
        "backlinks-stats",
        "backlinks-stats-year",
        "metrics",
        "top-pages",
        "all-backlinks-dofollow",
        "organic-competitors",
        "organic-keywords",
    } <= names
    assert "url-rating-history" not in names
    payload = b.as_dict()
    assert payload["calls"] == 26
    assert payload["units_model"] == 4_180
