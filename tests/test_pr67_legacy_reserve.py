# -*- coding: utf-8 -*-
"""Comprehensive tests for legacy constructor-bypass reservation floor (F5).

Validates that constructor-bypass instances (object.__new__(AhrefsSource))
strictly retain preexisting reservation floors without allowing budget escapes,
without refunding shrunken aggregates, and without granting free paid work.
"""

from __future__ import annotations

from datetime import date
from threading import RLock
from typing import Sequence

import pytest

from linkscope.sources import _ahrefs_exact, _exact_run
from linkscope.sources.ahrefs import AhrefsSource, COST_KEY_REFDOMAINS_EXACT
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, block_sockets

DAY = date(2026, 9, 13)
A = "a.example"
B = "b.example"
C = "c.example"
D = "d.example"


@pytest.fixture(autouse=True)
def no_network():
    with block_sockets():
        yield


def _make_bypass_source(
    *,
    cls: type[AhrefsSource] = AhrefsSource,
    budget: int = 10,
    reserved: int = 4,
    admitted: set[str] | None = None,
    refdomains: dict[str, int] | None = None,
    refused: bool = False,
) -> AhrefsSource:
    source = object.__new__(cls)
    source._state_lock = RLock()
    source._today = DAY
    source.exact_nonspam_row_budget = budget
    source._live_refdomains = dict(refdomains if refdomains is not None else {A: 4, B: 7})
    source._exact_nonspam_rows_reserved = reserved
    source._admitted_exact_nonspam_hosts = set(admitted if admitted is not None else {A})
    source._exact_nonspam_budget_refused = refused
    source.ledger = []
    source.planned_upper_units = source.requested_rows = source.returned_rows = 0
    source.measured_units = source.units_consumed = source.paid_calls = 0
    return source


def test_constructor_bypass_refused_when_exceeding_budget():
    """F5 core: reserve=4, budget=10, requesting 7 (4+7=11>10) is refused and reserve stays 4."""
    source = _make_bypass_source(budget=10, reserved=4, refdomains={A: 4, B: 7})

    allowed = source._reserve_exact_nonspam_rows(B)

    assert allowed is False
    assert source._exact_nonspam_rows_reserved == 4
    assert source._admitted_exact_nonspam_hosts == {A}
    assert source._exact_nonspam_budget_refused is True
    refusals = [row for row in source.ledger if row.endpoint == COST_KEY_REFDOMAINS_EXACT]
    assert len(refusals) == 1
    assert refusals[0].failed and refusals[0].measured_units == 0


def test_constructor_bypass_accepted_when_under_budget():
    """F5 core: reserve=4, budget=10, requesting 5 (4+5=9<=10) is accepted, reserve becomes 9."""
    source = _make_bypass_source(budget=10, reserved=4, refdomains={A: 4, B: 5, C: 2, D: 1})

    allowed = source._reserve_exact_nonspam_rows(B)

    assert allowed is True
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {A, B}
    assert source._exact_nonspam_budget_refused is False
    assert not any(row.endpoint == COST_KEY_REFDOMAINS_EXACT for row in source.ledger)

    # Next: C requires 2 rows (9 + 2 = 11 > 10) -> refused
    allowed_c = source._reserve_exact_nonspam_rows(C)
    assert allowed_c is False
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {A, B}
    assert source._exact_nonspam_budget_refused is True

    # Next: even though D requires only 1 row (9 + 1 = 10 <= 10), refusal is run-sticky
    allowed_d = source._reserve_exact_nonspam_rows(D)
    assert allowed_d is False
    assert source._exact_nonspam_rows_reserved == 9


def test_constructor_bypass_zero_initial_reserve_works_normally():
    """Valid zero-reserve constructor-bypass instances must behave normally."""
    source = _make_bypass_source(
        budget=10,
        reserved=0,
        admitted=set(),
        refdomains={A: 4, B: 5, C: 2},
    )

    # Admit A (4 <= 10)
    assert source._reserve_exact_nonspam_rows(A) is True
    assert source._exact_nonspam_rows_reserved == 4
    assert source._admitted_exact_nonspam_hosts == {A}

    # Admit B (4 + 5 = 9 <= 10)
    assert source._reserve_exact_nonspam_rows(B) is True
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {A, B}

    # Refuse C (9 + 2 = 11 > 10)
    assert source._reserve_exact_nonspam_rows(C) is False
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {A, B}
    assert source._exact_nonspam_budget_refused is True


def test_preexisting_refused_state_preserved():
    """An already-refused legacy instance remains refused even if requesting 0 or few rows."""
    source = _make_bypass_source(
        budget=10,
        reserved=4,
        refused=True,
        refdomains={A: 4, B: 1},
    )

    allowed = source._reserve_exact_nonspam_rows(B)
    assert allowed is False
    assert source._exact_nonspam_budget_refused is True
    assert source._exact_nonspam_rows_reserved == 4
    assert source._admitted_exact_nonspam_hosts == {A}


def test_shrunk_aggregates_preserve_floor_and_high_water():
    """Shrunk aggregates must never refund reserved rows or lower the floor."""
    # Scenario A: preexisting reserve is 4, but live aggregate for A is now smaller (e.g. 1)
    source = _make_bypass_source(
        budget=10,
        reserved=4,
        admitted={A},
        refdomains={A: 1, B: 7},
    )
    # 4 (floor) + 7 = 11 > 10 -> must be refused! Never grant free paid work from shrunken A
    allowed = source._reserve_exact_nonspam_rows(B)
    assert allowed is False
    assert source._exact_nonspam_rows_reserved == 4

    # Scenario B: admitted host subsequent refresh shrinks
    source2 = _make_bypass_source(
        budget=10,
        reserved=4,
        admitted={A},
        refdomains={A: 4, B: 5, C: 2},
    )
    assert source2._reserve_exact_nonspam_rows(B) is True
    assert source2._exact_nonspam_rows_reserved == 9

    # B shrinks in live refdomains to 2 with consistent snapshot proof
    source2._live_refdomains[B] = 2
    source2._exact_run_state.snapshots[B] = _exact_run.Snapshot(DAY, 2)
    # Refreshing B must preserve high-water mark 5 (9 total)
    assert source2._reserve_exact_nonspam_rows(B) is True
    assert source2._exact_nonspam_rows_reserved == 9

    # C requiring 2 rows (9 + 2 = 11 > 10) is still refused
    assert source2._reserve_exact_nonspam_rows(C) is False
    assert source2._exact_nonspam_rows_reserved == 9


@pytest.mark.parametrize(
    "invalid_reserved",
    [
        -1,
        -10,
        True,
        False,
        "four",
        3.14,
        None,
    ],
)
def test_invalid_legacy_reserved_values_fail_closed(invalid_reserved):
    """Invalid or negative reserved values must fail closed to prevent free work."""
    source = _make_bypass_source(
        budget=10,
        reserved=invalid_reserved,
        admitted={A},
        refdomains={A: 4, B: 1},
    )

    allowed = source._reserve_exact_nonspam_rows(B)
    assert allowed is False
    assert source._exact_nonspam_budget_refused is True


def test_admitted_hosts_without_reserve_fails_closed():
    """Non-empty admitted hosts with zero reserve cannot be safely reconstructed."""
    source = _make_bypass_source(
        budget=10,
        reserved=0,
        admitted={A},
        refdomains={A: 4, B: 1},
    )

    allowed = source._reserve_exact_nonspam_rows(B)
    assert allowed is False
    assert source._exact_nonspam_budget_refused is True


def test_cohort_admission_respects_legacy_reserve_floor():
    """admit_exact_nonspam_cohort incorporates legacy reserve floor atomically."""
    source = _make_bypass_source(
        budget=10,
        reserved=4,
        admitted={A},
        refdomains={A: 4, B: 3, C: 2, D: 2},
    )

    # Cohort [B, C]: 3 + 2 = 5 rows. Total = 4 + 5 = 9 <= 10 -> admitted
    assert source.admit_exact_nonspam_cohort([B, C]) is True
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {A, B, C}

    # Cohort [D]: 2 rows. Total = 9 + 2 = 11 > 10 -> refused
    assert source.admit_exact_nonspam_cohort([D]) is False
    assert source._exact_nonspam_rows_reserved == 9
    assert source._exact_nonspam_budget_refused is True


def test_managed_collection_scope_resets_legacy_floor():
    """Managed collection scope initializes a fresh envelope and does not inherit legacy floor."""
    source = _make_bypass_source(
        budget=10,
        reserved=4,
        admitted={A},
        refdomains={A: 4, B: 7},
    )

    # Under collection_scope, a fresh managed run is started
    with source._exact_run_scope(on=DAY, subjects=2):
        # Within managed scope, floor is reset to 0; state.legacy_reserve_floor == 0
        state = source._exact_run_state
        assert state.managed is True
        assert state.legacy_reserve_floor == 0
        assert source._exact_nonspam_rows_reserved == 0

    # Once closed, state is closed
    assert source._exact_run_state.closed is True
    # Subsequent operations are unusable on closed state
    assert not _exact_run.usable(source, source._exact_run_state)


def test_subclass_exact_nonspam_budget_hook_honored() -> None:
    """R1: Subclass overriding _exact_nonspam_budget() is honored during reservation."""

    class LowerBudgetSource(AhrefsSource):
        def _exact_nonspam_budget(self) -> int:
            return 5  # Restriction below attribute 10

    # Test via constructed instance: hook 5 vs aggregate 7 -> refused, reserved stays 0
    source_constructed = LowerBudgetSource(
        transport=FakeTransport(),
        api_key=DUMMY_API_KEY,
        today=DAY,
        retries=0,
        sleep=lambda _seconds: None,
        clock=lambda: 0.0,
        exact_nonspam_row_budget=10,
    )
    source_constructed._live_refdomains[A] = 7
    allowed = source_constructed._reserve_exact_nonspam_rows(A)
    assert allowed is False
    assert source_constructed._exact_nonspam_rows_reserved == 0
    assert source_constructed._exact_nonspam_budget_refused is True

    # Test via constructor-bypass instance
    source_bypass = _make_bypass_source(
        cls=LowerBudgetSource,
        budget=10,
        reserved=0,
        admitted=set(),
        refdomains={A: 7},
    )
    allowed_bypass = source_bypass._reserve_exact_nonspam_rows(A)
    assert allowed_bypass is False
    assert source_bypass._exact_nonspam_rows_reserved == 0
    assert source_bypass._exact_nonspam_budget_refused is True


def test_ahrefs_exact_reserve_unique_hosts_monkeypatch_seam_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2: Monkeypatching _ahrefs_exact._reserve_unique_hosts is preserved and executed."""
    calls: list[list[str]] = []
    orig = _ahrefs_exact._reserve_unique_hosts

    def spy(self: AhrefsSource, hosts: Sequence[str]) -> bool:
        calls.append(list(hosts))
        return orig(self, hosts)

    monkeypatch.setattr(_ahrefs_exact, "_reserve_unique_hosts", spy)

    source = _make_bypass_source(budget=10, reserved=0, admitted=set(), refdomains={A: 3})
    ok = source._reserve_exact_nonspam_rows(A)

    assert ok is True
    assert calls == [[A]]
    assert _ahrefs_exact._reserve_unique_hosts is spy

    source._live_refdomains[B] = 2
    ok_b = source._reserve_exact_nonspam_rows(B)
    assert ok_b is True
    assert calls == [[A], [B]]
    assert _ahrefs_exact._reserve_unique_hosts is spy


def test_legacy_floor_and_hook_interaction() -> None:
    """R1/F5: Legacy floor (4) and hook budget (8) interact: 4 + 5 = 9 > 8 -> refused."""

    class HookBudgetSource(AhrefsSource):
        def _exact_nonspam_budget(self) -> int:
            return 8

    # Attribute budget is 10, but hook lowers authority to 8; legacy floor is 4
    source = _make_bypass_source(
        cls=HookBudgetSource,
        budget=10,
        reserved=4,
        admitted={A},
        refdomains={A: 4, B: 5},
    )

    # Requesting B (5 rows): proposed_reserved = 5 + 4 = 9 > 8 (hook) -> refused
    allowed = source._reserve_exact_nonspam_rows(B)
    assert allowed is False
    assert source._exact_nonspam_rows_reserved == 4
    assert source._admitted_exact_nonspam_hosts == {A}
    assert source._exact_nonspam_budget_refused is True
