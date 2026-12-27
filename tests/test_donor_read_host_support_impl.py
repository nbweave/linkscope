# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004 section 14.1 (reachable host support). Synthetic one-subject
results (helpers of test_donor_read_integrity_impl; the falsifier covers real sessions and several subjects): a
host_cap row extends the limit only with per_host genuinely dispatched rows of its host EARLIER in row order and below
their own subject's limit; support from beyond the quota never counts, and a result with several subjects is computed
as a least fixed point.
"""

from __future__ import annotations

from typing import Any

from linkscope.pipeline.donor_read_plan import eligible_order
from tests.test_donor_read_integrity_impl import (  # noqa: F401 - _offline is the autouse socket guard
    CLIENT, _offline, admitted, build, donors, hosted, planned, read_row, skipped_row)


def placed(ranks_of_group: Any, count: int = 14) -> list[dict[str, Any]]:
    """``count`` donors, three on one host, with paths varied until the group's planner ranks satisfy the predicate."""
    for seed in range(500):
        found = donors(count - 3)
        found += [{**donors(1)[0], "url_from": f"https://shared-h.example/p{seed}-{i}",
                   "root_name_source": f"shared-h-{i}.example"} for i in range(3)]
        order = eligible_order(CLIENT, 0, found)[0]
        if ranks_of_group(sorted(c.rank for c in order if c.host == "shared-h.example")):
            return found
    raise AssertionError("bounded fixture generation failed")


def keys(result: Any, raw: dict[str, Any], c: list[Any], ranks: list[int]) -> list[bool]:
    mapping = admitted(result, raw)
    return [(CLIENT, c[rank].donor_domain) in mapping for rank in ranks]


def test_a_genuinely_supported_host_cap_extends_and_support_after_it_does_not_count() -> None:
    found = hosted(10, (3,))
    result, raw, c = build(lambda c: planned(c), found=found)
    assert len(admitted(result, raw)) == 12
    rows = list(result.rows)
    cap = next(r for r in rows if r["outcome"] == "not_attempted:host_cap")
    late = [cap, *[r for r in rows if r is not cap]]  # the cap is recorded before every dispatch of its host
    reordered = type(result)(**{**vars(result), "rows": late})
    assert len(admitted(reordered, raw)) == 11


def test_support_from_rows_beyond_the_quota_never_counts() -> None:
    """The host's other two donors sit at ranks 12 and 13, past the quota: refused rows cannot support a cap at a
    lower rank, even recorded earlier in row order."""
    found = placed(lambda ranks: ranks[0] < 12 and ranks[1:] == [12, 13])
    order = eligible_order(CLIENT, 0, found)[0]
    shared = [x.rank for x in order if x.host == "shared-h.example"]

    def rows(c: list[Any]) -> list[dict[str, Any]]:
        outside = [read_row(c[r], f"r{n:03d}") for n, r in enumerate(shared[1:], start=1)]
        inside = [skipped_row(x, "r099") if x.rank == shared[0] else read_row(x, f"r{x.rank + 10:03d}")
                  for x in c[:12]]
        return [*outside, *inside]

    result, raw, c = build(rows, found=found)
    assert keys(result, raw, c, [12, 13]) == [False, False] and len(admitted(result, raw)) == 11


# ---- a chain of supports needs more than one pass ----------------------------------------------------------------

RIVAL = "rival.example"
SHA = "ab" * 32


def _donor(domain: str, host: str, path: str, root: str) -> dict[str, Any]:
    return {**donors(1)[0], "url_from": f"https://{host}{path}", "root_name_source": root,
            "url_to": f"https://{domain}/services"}


def _row(order: list[list[Any]], j: int, rank: int, outcome: str = "read_whole") -> dict[str, Any]:
    from linkscope.pagereads.reading_context import context_sha256, reading_context

    candidate, domain = order[j][rank], (CLIENT, RIVAL)[j]
    base = {"j": j, "subject": domain, "donor_index": candidate.index, "rank": rank,
            "donor_domain": candidate.donor_domain, "outcome": outcome, "attempted": outcome == "read_whole",
            "nodes": []}
    if outcome != "read_whole":
        return base
    context = reading_context(candidate.url_from, candidate.url_from, domain, "utf-8", [candidate.row["url_to"]])
    node = {"node_id": f"dom1:{SHA}:3", "preorder": 3, "link_key": f"https://{domain}/services",
            "reading": "crowd", "basis": ["location:comment"], "verdict": "admitted:whole", "scope": "whole"}
    return {**base, "dom_complete": True, "capture_sha256": SHA, "final_key": candidate.url_from, "charset": "utf-8",
            "nodes": [node], "context_sha256": context_sha256(SHA, context)}


def _chain_world() -> tuple[list[list[Any]], list[tuple[str, list[dict[str, Any]]]]]:
    """A: two donors on host X (a1, a2) and 11 of its own. B: three on host Y and one on X (bx) at rank 12, and 9 of
    its own. B's third Y donor is host-capped (rank < 12), which is what makes bx (rank 12) reachable."""
    for seed in range(3000):
        a = [_donor(CLIENT, "x.example", f"/a{seed}-{i}", f"xa-{i}.example") for i in range(2)]
        a += [_donor(CLIENT, f"ua{i}.example", f"/p{seed}", f"ua{i}.example") for i in range(11)]
        b = [_donor(RIVAL, "y.example", f"/b{seed}-{i}", f"yb-{i}.example") for i in range(3)]
        b += [_donor(RIVAL, "x.example", f"/bx{seed}", "xb.example")]
        b += [_donor(RIVAL, f"ub{i}.example", f"/p{seed}", f"ub{i}.example") for i in range(9)]
        order = [eligible_order(CLIENT, 0, a)[0], eligible_order(RIVAL, 1, b)[0]]
        xa = sorted(c.rank for c in order[0] if c.host == "x.example")
        yb = sorted(c.rank for c in order[1] if c.host == "y.example")
        bx = next(c.rank for c in order[1] if c.host == "x.example")
        if xa[1] < 12 and yb[2] < 12 and bx == 12:
            return order, [(CLIENT, a), (RIVAL, b)]
    raise AssertionError("bounded fixture generation failed")


def test_a_supported_extension_that_makes_another_subjects_row_reachable_is_followed() -> None:
    from linkscope.pipeline.donor_read_hook import canonical_rows
    from linkscope.pipeline.donor_read_plan import POLICY, policy_sha256, sample_sha256

    order, subjects = _chain_world()
    xa = sorted(c.rank for c in order[0] if c.host == "x.example")
    yb = sorted(c.rank for c in order[1] if c.host == "y.example")
    first = _row(order, 0, xa[0])
    b_rows = [_row(order, 1, r, "not_attempted:host_cap") if r == yb[2] else _row(order, 1, r) for r in range(13)]
    a_rows = [_row(order, 0, r, "not_attempted:host_cap") if r == xa[1] else _row(order, 0, r)
              for r in range(13) if r != xa[0]]
    from types import SimpleNamespace

    found = [{**row, "id": f"r{n:03d}"} for n, row in enumerate([first, *b_rows, *a_rows], start=1)]
    result = SimpleNamespace(rows=found, policy_id=POLICY["policy_id"], policy_sha256=policy_sha256(),
                             sample_sha256=sample_sha256(subjects),
                             snapshots=[(d, tuple(canonical_rows(ds))) for d, ds in subjects])
    raw = {"client": {"domain": CLIENT, "donors": subjects[0][1]},
           "competitors": [{"domain": RIVAL, "donors": subjects[1][1]}]}
    mapping = admitted(result, raw)
    # B's cap extends B to 13 (bx at rank 12 is read), and bx then supports A's cap: A's rank 12 is admitted
    assert (RIVAL, order[1][12].donor_domain) in mapping and (CLIENT, order[0][12].donor_domain) in mapping
