"""Fail-closed offline tests for evaluate_preflight input and unknown balance."""

from __future__ import annotations

import pytest

from linkscope.budget.gate import evaluate_preflight


def test_evaluate_preflight_rejects_unknown_policy_outside_warn_refuse_skip() -> None:
    with pytest.raises(ValueError, match="unknown_policy"):
        evaluate_preflight(object(), 3, unknown_policy="proceed")


def test_evaluate_preflight_refuse_when_limits_and_usage_raises() -> None:
    class RaisingUsageSource:
        def limits_and_usage(self) -> object:
            raise RuntimeError("limits unavailable")

    gate = evaluate_preflight(RaisingUsageSource(), 3, unknown_policy="refuse")

    assert gate.allowed is False
    assert gate.reason == "unknown_balance"
    assert gate.unknown is True
    assert gate.skipped is False
    assert gate.needed is None


def test_operator50000_measured44900_effective44900() -> None:
    from linkscope.budget.gate import (
        PreflightGate,
        _evaluate_collect_preflight_evidence,
        evaluate_collect_preflight,
    )
    from linkscope.sources.base import LimitsAndUsage

    class MeasuredSource:
        def limits_and_usage(self) -> LimitsAndUsage:
            return LimitsAndUsage(
                subscription="Standard",
                units_limit_workspace=400000,
                units_usage_workspace=308206,
                units_limit_api_key=50000,
                units_usage_api_key=5100,
                usage_reset_date=None,
                remaining=44900,
                reset_day=14,
            )

    # 1. Operator ceiling 50000 > measured 44900 -> effective is 44900
    gate1 = evaluate_collect_preflight(
        MeasuredSource(),
        3,
        remaining=50000,
        auto_selection=False,
    )
    assert type(gate1) is PreflightGate
    assert gate1.allowed is True

    ev1 = _evaluate_collect_preflight_evidence(
        MeasuredSource(),
        3,
        remaining=50000,
        auto_selection=False,
    )
    assert ev1.operator_ceiling == 50000
    assert ev1.measured == 44900
    assert ev1.effective == 44900

    # 2. Operator ceiling 40000 < measured 44900 -> effective is 40000
    gate2 = evaluate_collect_preflight(
        MeasuredSource(),
        3,
        remaining=40000,
        auto_selection=False,
    )
    assert type(gate2) is PreflightGate
    assert gate2.allowed is True

    ev2 = _evaluate_collect_preflight_evidence(
        MeasuredSource(),
        3,
        remaining=40000,
        auto_selection=False,
    )
    assert ev2.operator_ceiling == 40000
    assert ev2.measured == 44900
    assert ev2.effective == 40000


def test_6650_admit_6649_refuse() -> None:
    from linkscope.budget.gate import evaluate_collect_preflight
    from linkscope.sources.base import PreflightRefused

    # Needed units for 3 competitors, Standard plan, 100 sample, manual selection, 25/25 limits:
    # client: 50 base + 25 DR + 100 BL + 100 Class + 250 Anchors + 200 TopPages + 200 OrgKW = 925
    # competitors x3: (50 base + 25 DR + 200 TopPages + 200 OrgKW) * 3 = 475 * 3 = 1425
    # total upper estimate = 6650
    # Boundary: remaining 6650 admits, remaining 6649 refuses.
    gate_admit = evaluate_collect_preflight(
        None,
        3,
        remaining=6650,
        auto_selection=False,
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
    )
    assert gate_admit.allowed is True
    assert gate_admit.needed == 6650
    assert gate_admit.remaining_after_dept == 6650

    with pytest.raises(PreflightRefused) as exc_info:
        evaluate_collect_preflight(
            None,
            3,
            remaining=6649,
            auto_selection=False,
            backlink_sample_limit=100,
            top_pages_limit=25,
            organic_keywords_limit=25,
        )
    assert "needed 6650" in str(exc_info.value)
    assert "remaining_after_dept 6649" in str(exc_info.value)


def test_skip_no_measure() -> None:
    class ExplodingSource:
        def limits_and_usage(self) -> object:
            raise AssertionError("limits_and_usage should not be called when unknown_policy is skip")

    gate = evaluate_preflight(ExplodingSource(), 3, unknown_policy="skip")
    assert gate.allowed is True
    assert gate.skipped is True
    assert gate.unknown is True
    assert gate.reason == "skipped_by_operator"


def test_measurement_error_with_injected() -> None:
    from linkscope.budget.gate import (
        _evaluate_collect_preflight_evidence,
        evaluate_collect_preflight,
    )
    from linkscope.sources.base import PreflightRefused

    class ErrorSource:
        def limits_and_usage(self) -> object:
            raise RuntimeError("API error on limits_and_usage")

    # Injected 50000 survives error and admits
    gate = evaluate_collect_preflight(
        ErrorSource(),
        3,
        remaining=50000,
        auto_selection=False,
    )
    assert gate.allowed is True

    ev = _evaluate_collect_preflight_evidence(
        ErrorSource(),
        3,
        remaining=50000,
        auto_selection=False,
    )
    assert ev.operator_ceiling == 50000
    assert ev.measured is None
    assert ev.effective == 50000

    # Injected 1000 survives error and refuses
    with pytest.raises(PreflightRefused):
        evaluate_collect_preflight(
            ErrorSource(),
            3,
            remaining=1000,
            auto_selection=False,
        )


def test_malformed_limits_and_usage_treated_as_measurement_failure_injected_survives() -> None:
    from linkscope.budget.gate import evaluate_collect_preflight, evaluate_preflight

    class MalformedRemainingTypeSource:
        def limits_and_usage(self) -> object:
            class Dummy:
                remaining = "not_an_int"
                reset_day = "not_an_int"
            return Dummy()

    class MalformedReturnSource:
        def limits_and_usage(self) -> object:
            return "string_is_not_limits_and_usage"

    for src in [MalformedRemainingTypeSource(), MalformedReturnSource()]:
        # Injected ceiling survives malformed measurement and admits
        gate = evaluate_collect_preflight(src, 3, remaining=50000, auto_selection=False)
        assert gate.allowed is True

        # Without injected ceiling, falls back to unknown policy
        warn_gate = evaluate_preflight(src, 3, unknown_policy="warn")
        assert warn_gate.allowed is True
        assert warn_gate.unknown is True

        refuse_gate = evaluate_preflight(src, 3, unknown_policy="refuse")
        assert refuse_gate.allowed is False
        assert refuse_gate.unknown is True
        assert refuse_gate.reason == "unknown_balance"


def test_dynamic_type_equality_preflight_gate() -> None:
    from linkscope.budget.gate import evaluate_preflight, PreflightGate

    gate = evaluate_preflight(None, 3, remaining=50000)
    assert type(gate) is PreflightGate
    assert type(gate).__name__ == "PreflightGate"
    assert type(gate).__bases__ == (object,)


def _measured_source(row_budget: int = 0) -> object:
    """Minimal source shape the collect gate reads, with a known balance."""
    from linkscope.sources.base import LimitsAndUsage

    class MeasuredSource:
        _plan = "Standard"
        _field_cost_mode = "vendor"

        exact_nonspam_row_budget = row_budget

        def __init__(self) -> None:
            from linkscope.budget.units import RowLimits

            self._row_limits = RowLimits(top_pages=25, organic_keywords=25)

        def limits_and_usage(self) -> LimitsAndUsage:
            return LimitsAndUsage(
                subscription="Standard",
                units_limit_workspace=400000,
                units_usage_workspace=0,
                units_limit_api_key=50000,
                units_usage_api_key=0,
                usage_reset_date=None,
                remaining=50000,
                reset_day=14,
            )

    return MeasuredSource()


def test_collect_preflight_reserves_the_exact_nonspam_budget_before_paying() -> None:
    """The reserve must reach the gate through the source's own row limits.

    The gate never sees the CLI setting directly; it reads ``_row_limits`` off
    the constructed source. If that wiring breaks, an enabled run would be
    admitted against an estimate that ignores every refdomains page it is
    about to buy.
    """
    from linkscope.budget.gate import evaluate_collect_preflight

    depths = dict(
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
        auto_selection=False,
    )
    off = evaluate_collect_preflight(
        _measured_source(),
        3,
        unknown_policy="warn",
        **depths,
    )
    on = evaluate_collect_preflight(
        _measured_source(12000),
        3,
        unknown_policy="warn",
        **depths,
    )
    assert off.needed == 6650
    # 48 full pages of 250 rows at 2 units, plus a short and an empty terminal
    # request per subject at the 50-unit floor: 24000 + 400.
    assert on.needed == 31050
    assert on.allowed is True
    # The whole point of the 12000 ceiling: it still fits a 50000 key balance.
    assert on.needed is not None and on.needed < 50000


def test_collect_preflight_refuses_a_budget_the_balance_cannot_cover() -> None:
    from linkscope.budget.gate import evaluate_collect_preflight
    from linkscope.sources.base import PreflightRefused

    with pytest.raises(PreflightRefused):
        evaluate_collect_preflight(
            _measured_source(200_000),
            3,
            unknown_policy="warn",
            backlink_sample_limit=100,
            top_pages_limit=25,
            organic_keywords_limit=25,
            auto_selection=False,
        )
