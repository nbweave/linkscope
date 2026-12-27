"""Focused lock of the tariff-stage vs run-level HORIZON split."""

from __future__ import annotations

from linkscope.pipeline.diagnostics import (
    REVIEW_CODES,
    TARIFF_REVIEW_CODES,
    map_status,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.tariffs.document import result_status
from linkscope.tariffs.models import Diagnostic

RR = ResultStatus.REQUIRES_REVIEW
SW = ResultStatus.SUCCESS_WITH_WARNINGS
OK = ResultStatus.SUCCESS


def _bag(*names: str) -> list[Diagnostic]:
    return [Diagnostic(code=name) for name in names]


def test_empty_bag_is_success_on_both_layers() -> None:
    assert map_status([]) is OK
    assert result_status([], False) is OK
    assert result_status([], True) is OK


def test_horizon_is_tariff_review_and_run_warning() -> None:
    code = DiagnosticCode.HORIZON_UNREACHABLE
    assert code not in REVIEW_CODES
    assert map_status([code]) is SW
    assert map_status([code], monotonicity=True) is SW
    assert result_status(_bag(code.value), False) is RR
    assert result_status(_bag(code.value), True) is RR


def test_monotonicity_review_stays_conditional() -> None:
    code = DiagnosticCode.TARIFF_MONOTONICITY_BROKEN
    bag = _bag(code.value)
    assert map_status([code], monotonicity=False) is SW
    assert map_status([code], monotonicity=True) is RR
    assert result_status(bag, False) is SW
    assert result_status(bag, True) is RR


def test_forecast_potential_only_keeps_the_inverse_split() -> None:
    code = DiagnosticCode.FORECAST_POTENTIAL_ONLY
    bag = _bag(code.value)
    assert map_status([code]) is RR
    assert result_status(bag, False) is SW
    assert result_status(bag, True) is SW


def test_horizon_mixed_with_a_warning_stays_split() -> None:
    names = (
        DiagnosticCode.HORIZON_UNREACHABLE.value,
        DiagnosticCode.TARIFF_MIX_DEVIATES.value,
    )
    codes = [DiagnosticCode(name) for name in names]
    assert map_status(codes) is SW
    assert result_status(_bag(*names), False) is RR


def test_order_and_duplicates_do_not_change_horizon_status() -> None:
    horizon = DiagnosticCode.HORIZON_UNREACHABLE.value
    mix = DiagnosticCode.TARIFF_MIX_DEVIATES.value
    assert result_status(_bag(horizon, mix), False) is RR
    assert result_status(_bag(mix, horizon, horizon), False) is RR
    assert result_status(_bag(mix, horizon), False) is RR


def test_unknown_diagnostic_string_stays_a_warning() -> None:
    bag = _bag("NOT_A_REAL_DIAGNOSTIC_CODE")
    assert result_status(bag, False) is SW
    assert result_status(bag, True) is SW


def test_tariff_review_codes_is_horizon_only_and_immutable() -> None:
    assert TARIFF_REVIEW_CODES == frozenset({DiagnosticCode.HORIZON_UNREACHABLE})
    assert type(TARIFF_REVIEW_CODES) is frozenset
