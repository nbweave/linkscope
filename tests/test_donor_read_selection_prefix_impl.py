# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004 section 13.1 (S1): the admitted rows of a subject form a
reachable ordered selection. Synthetic results (helpers of test_donor_read_integrity_impl), no session, no network.
"""

from __future__ import annotations

from typing import Any

from tests.test_donor_read_integrity_impl import (  # noqa: F401 - _offline is the autouse socket guard
    CLIENT, _offline, admitted, build, hosted, planned, read_row, skipped_row)


def reads(c: list[Any], ranks: range) -> list[dict[str, Any]]:
    return [read_row(c[rank], f"r{rank + 1:03d}") for rank in ranks]


def keys_of(result: Any, raw: dict[str, Any], c: list[Any], ranks: list[int]) -> list[bool]:
    mapping = admitted(result, raw)
    return [(CLIENT, c[rank].donor_domain) in mapping for rank in ranks]


def _capped_rank(c: list[Any], rows: list[dict[str, Any]]) -> int:
    return next(r["rank"] for r in rows if r["outcome"] == "not_attempted:host_cap")


def test_a_host_cap_inside_the_prefix_admits_the_replacement() -> None:
    """Old: a bare diagnostic (distinct hosts) extended the limit. New: a genuine cap (host already at per_host)."""
    result, raw, c = build(lambda c: planned(c), found=hosted(10, (3,)))
    cap = _capped_rank(c, result.rows)
    assert keys_of(result, raw, c, [cap, 12]) == [False, True]


def test_a_gap_neither_extends_nor_refuses_the_other_rows() -> None:
    """A solo candidate has no row: it adds no capacity, and the other reads and the genuine replacement stay."""
    found = hosted(10, (3,))
    result, raw, c = build(lambda c: planned(c, skip=(next(x.rank for x in c if x.host.startswith("donor-")),)), found=found)
    gap = next(x.rank for x in c if x.host.startswith("donor-"))
    admitted_ = keys_of(result, raw, c, list(range(13)))
    assert not admitted_[gap] and sum(admitted_) == 11 and admitted_[12 if gap != 12 else 11]


def test_a_cap_below_the_limit_after_a_gap_still_extends() -> None:
    found = hosted(10, (3,))
    probe, _raw, c = build(lambda c: planned(c), found=found)
    cap, gap = _capped_rank(c, probe.rows), next(x.rank for x in c if x.host.startswith("donor-"))
    assert gap < cap  # the fixture's hash order: the gap comes first
    result, raw, c = build(lambda c: planned(c, skip=(gap,)), found=found)
    assert keys_of(result, raw, c, [gap, cap, 12]) == [False, False, True]


def test_a_cap_at_or_beyond_the_limit_never_extends() -> None:
    result, raw, c = build(lambda c: reads(c, range(12)) + [skipped_row(c[12], "r020"), read_row(c[13], "r021")], 14)
    assert keys_of(result, raw, c, [11, 13]) == [True, False]


def test_a_diagnostic_past_the_quota_cannot_bootstrap_a_read() -> None:
    result, raw, c = build(lambda c: reads(c, range(12)) + [skipped_row(c[13], "r020"), read_row(c[12], "r021")], 14)
    assert keys_of(result, raw, c, [11, 12]) == [True, False]


def test_a_candidate_claimed_under_two_row_ids_adds_no_capacity() -> None:
    result, raw, c = build(lambda c: reads(c, range(12)) + [skipped_row(c[0], "r020"), read_row(c[12], "r021")], 13)
    assert keys_of(result, raw, c, [0, 1, 12]) == [False, True, False]


def test_a_malformed_row_in_the_walk_raises_nothing() -> None:
    # unhashable j/rank make the whole result malformed (contract 12.5): nothing is promoted, nothing is raised
    result, raw, c = build(lambda c: reads(c, range(3)) + [{"j": [0], "rank": {"x": 1}, "outcome": []}], 13)
    assert keys_of(result, raw, c, [0, 2]) == [False, False]
    # a hashable row that is merely not a valid candidate is a gap that refuses only itself
    result, raw, c = build(lambda c: reads(c, range(3)) + [{"j": 99, "rank": "x", "outcome": 5}], 13)
    assert keys_of(result, raw, c, [0, 2]) == [True, True]


def test_chained_host_caps_each_extend_the_limit_once() -> None:
    result, raw, c = build(lambda c: planned(c), found=hosted(8, (3, 3)))
    assert sum(r["outcome"] == "not_attempted:host_cap" for r in result.rows) == 2
    assert len(admitted(result, raw)) == 12
