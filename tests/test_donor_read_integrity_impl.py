# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004 sections 12.3 (admission side) and 12.5.

Synthetic results (no session, no network) whose rows carry a context_sha256 recomputed from the row's own inputs, so
each rule can be broken alone: the context hash, the closed reasons and identity of a limit-extending row, node
preorders, the result's policy / sample / snapshots against raw.json, and malformed data.
"""

from __future__ import annotations

import copy
import dataclasses
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from linkscope.pipeline import donor_reads_record as record
from tests.offline_ahrefs import block_sockets

CLIENT = "client.example"
SHA = "ab" * 32
TARGET = "https://client.example/services"


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


def donors(count: int) -> list[dict[str, Any]]:
    return [{"url_from": f"https://donor-{i}.example/post", "root_name_source": f"donor-{i}.example",
             "url_to": TARGET, "is_spam": False, "is_content": False, "link_type": "text", "is_dofollow": True,
             "domain_rating_source": 20} for i in range(count)]


def raw_of(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"client": {"domain": CLIENT, "donors": rows}, "competitors": []}


def _context(candidate: Any, final_key: Any = None, charset: Any = None) -> str:
    from linkscope.pagereads.reading_context import context_sha256, reading_context

    url_to = candidate.row.get("url_to")
    return context_sha256(SHA, reading_context(candidate.url_from, final_key, CLIENT, charset,
                                                [url_to] if isinstance(url_to, str) else []))


def read_row(candidate: Any, rid: str, preorders: tuple[int, ...] = (3,), **extra: Any) -> dict[str, Any]:
    nodes = [{"node_id": f"dom1:{SHA}:{p}", "preorder": p, "link_key": TARGET, "reading": "crowd",
              "basis": ["location:comment"], "verdict": "admitted:whole", "scope": "whole"} for p in preorders]
    return {"id": rid, "j": 0, "subject": CLIENT, "donor_index": candidate.index, "rank": candidate.rank,
            "donor_domain": candidate.donor_domain, "outcome": "read_whole", "dom_complete": True,
            "attempted": True, "capture_sha256": SHA, "final_key": TARGET, "charset": "utf-8", "nodes": nodes,
            "context_sha256": _context(candidate, TARGET, "utf-8"), **extra}


def skipped_row(candidate: Any, rid: str, outcome: str = "not_attempted:host_cap") -> dict[str, Any]:
    return {"id": rid, "j": 0, "subject": CLIENT, "donor_index": candidate.index, "rank": candidate.rank,
            "donor_domain": candidate.donor_domain, "outcome": outcome, "nodes": [], "attempted": False}


def hosted(solo: int, groups: tuple[int, ...] = ()) -> list[dict[str, Any]]:
    """``solo`` donors on their own hosts, then one group of donors per entry of ``groups`` sharing one host."""
    found = donors(solo)
    for g, size in enumerate(groups):
        found += [{**donors(1)[0], "url_from": f"https://shared-{g}.example/p{i}",
                   "root_name_source": f"shared-{g}-{i}.example"} for i in range(size)]
    return found


def planned(candidates: list[Any], cap: str = "not_attempted:host_cap", skip: tuple[int, ...] = ()) -> list[dict[str, Any]]:
    """The rows the planner writes for one subject (quota 12): a read per dispatched candidate, ``cap`` for a candidate
    whose host already has per_host dispatched rows (it does not use quota); ``skip`` ranks leave no row."""
    hosts: Counter[str] = Counter()
    out, served = [], 0
    for x in candidates:
        if served == 12:
            break
        rid = f"r{x.rank + 1:03d}"
        if hosts[x.host] >= 2:
            row = skipped_row(x, rid, cap)
        else:
            hosts[x.host] += 1
            served += 1
            row = read_row(x, rid)
        out.append(row) if x.rank not in skip else None
    return out


def build(rows_of: Any, count: int = 1, found: list[dict[str, Any]] | None = None) -> tuple[Any, dict[str, Any], list[Any]]:
    """(result, raw, candidates) for one subject with ``count`` eligible donors (or ``found``); rows_of(candidates)
    gives the rows."""
    from linkscope.pipeline.donor_read_hook import canonical_rows
    from linkscope.pipeline.donor_read_plan import POLICY, eligible_order, policy_sha256, sample_sha256

    found = found or donors(count)
    candidates = eligible_order(CLIENT, 0, found)[0]
    result = SimpleNamespace(
        rows=rows_of(candidates), snapshots=[(CLIENT, tuple(canonical_rows(found)))], policy_id=POLICY["policy_id"],
        policy_sha256=policy_sha256(), sample_sha256=sample_sha256([(CLIENT, found)]))
    return result, raw_of(found), candidates


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    return record.admitted_page_evidence(result, raw)[0]


def one() -> tuple[Any, dict[str, Any], list[Any]]:
    return build(lambda c: [read_row(c[0], "r001")])


def changed(result: Any, **fields: Any) -> Any:
    return dataclasses.replace(result, **fields) if dataclasses.is_dataclass(result) else \
        SimpleNamespace(**{**vars(result), **fields})


def with_row(result: Any, change: Any) -> Any:
    found = copy.deepcopy(result.rows)
    change(found[0])
    return changed(result, rows=found)


def test_the_control_row_admits() -> None:
    result, raw, _ = one()
    assert len(admitted(result, raw)) == 1 and record.refused_rows(result) == []


@pytest.mark.parametrize("change", [
    lambda r: r.update(context_sha256="0" * 64),
    lambda r: r.pop("context_sha256"),
    lambda r: r.update(final_key="https://client.example/other"),
    lambda r: r.update(final_key=None),
    lambda r: r.update(charset="windows-1251"),
    lambda r: r.update(charset=None),
], ids=["hash", "hash_removed", "final_key", "final_key_none", "charset", "charset_none"])
def test_a_row_whose_context_differs_from_its_hash_admits_nothing(change: Any) -> None:
    result, raw, _ = one()
    tampered = with_row(result, change)
    assert admitted(tampered, raw) == {} and record.refused_rows(tampered) == ["r001"]


def test_a_row_hashed_for_another_target_admits_nothing() -> None:
    result, raw, _ = one()
    other = [{**raw["client"]["donors"][0], "url_to": "https://client.example/else"}]
    from linkscope.pipeline.donor_read_hook import canonical_rows
    from linkscope.pipeline.donor_read_plan import sample_sha256

    result = changed(result, snapshots=[(CLIENT, tuple(canonical_rows(other)))],
                     sample_sha256=sample_sha256([(CLIENT, other)]))
    assert admitted(result, raw_of(other)) == {}


# ---- the selection limit ---------------------------------------------------------------------------------------

def _thirteen(extra: Any) -> tuple[Any, dict[str, Any]]:
    result, raw, _ = build(lambda c: [read_row(x, f"r{x.rank + 1:03d}") for x in c[:12]] + extra(c), count=13)
    return result, raw


def test_the_thirteenth_candidate_is_outside_the_limit() -> None:
    result, raw = _thirteen(lambda c: [read_row(c[12], "r013")])
    assert len(admitted(result, raw)) == 12


def _reads_after(c: list[Any], upto: int) -> list[dict[str, Any]]:
    """Reads of ranks 1..11 and ranks 12..upto: rank 0 is left for a diagnostic row."""
    return [read_row(x, f"r{x.rank + 1:03d}") for x in c[1:upto + 1]]


def test_a_genuine_host_cap_substitution_admits_every_read_once() -> None:
    """Old (13.1 first text): any closed diagnostic extended the limit. New: only a host_cap row whose host already had
    per_host dispatched rows does, and a duplicate twin of it adds nothing."""
    found = hosted(10, (3,))
    result, raw, c = build(lambda c: planned(c), found=found)
    reads_ = [r for r in result.rows if r["outcome"] == "read_whole"]
    assert len(reads_) == 12 and len(admitted(result, raw)) == 12
    twin = next(r for r in result.rows if r["outcome"] == "not_attempted:host_cap")
    doubled = changed(result, rows=[*result.rows, {**twin, "id": "r099"}])
    assert len(admitted(doubled, raw)) == 11  # the twin makes the rank a duplicate: no capacity, the last read is out


@pytest.mark.parametrize("outcome", ["not_attempted:run_reserve", "not_attempted:donor_budget",
                                     "not_attempted:request_cap", "not_attempted:run_deadline"])
def test_only_a_host_cap_extends_the_limit(outcome: str) -> None:
    """Old: every one of the five closed reasons extended the limit. New: the other four are valid popped rows that
    extend nothing (the planner counts them served), even when the host is at its cap."""
    found = hosted(10, (3,))
    result, raw, c = build(lambda c: planned(c, cap=outcome), found=found)
    assert len(admitted(result, raw)) == 11  # the 12th read is past the quota: nothing was left unspent


def test_a_sticky_donor_budget_cannot_admit_a_forged_read_past_the_quota() -> None:
    result, raw, c = build(lambda c: [read_row(x, f"r{x.rank + 1:03d}") for x in c[:5]]
                           + [skipped_row(x, f"r{x.rank + 1:03d}", "not_attempted:donor_budget") for x in c[5:12]]
                           + [read_row(c[12], "r013")], count=13)
    assert (CLIENT, c[12].donor_domain) not in admitted(result, raw) and len(admitted(result, raw)) == 5


def test_a_host_cap_row_without_per_host_dispatched_rows_extends_nothing() -> None:
    """Self-supporting claim: its host has no dispatched rows before it."""
    result, raw, c = build(lambda c: [read_row(x, f"r{x.rank + 1:03d}") for x in c[:3]]
                           + [skipped_row(c[3], "r020")] + [read_row(x, f"r{x.rank + 1:03d}") for x in c[4:13]], count=13)
    assert (CLIENT, c[12].donor_domain) not in admitted(result, raw) and len(admitted(result, raw)) == 11


@pytest.mark.parametrize("make", [
    lambda c: {**skipped_row(c[0], "r020"), "outcome": "not_attempted:made_up"},
    lambda c: {**skipped_row(c[0], "r020"), "outcome": "unavailable:fetch_error"},
    lambda c: {**skipped_row(c[0], "r020"), "rank": 99},
    lambda c: {**skipped_row(c[0], "r020"), "donor_index": 999},
    lambda c: {**skipped_row(c[0], "r020"), "donor_domain": "elsewhere.example"},
    lambda c: {**skipped_row(c[0], "r020"), "subject": "other.example"},
], ids=["made_up", "attempted_outcome", "rank_out_of_range", "wrong_index", "wrong_domain", "wrong_subject"])
def test_an_unbound_or_unclosed_diagnostic_never_extends_the_limit(make: Any) -> None:
    result, raw, c = build(lambda c: _reads_after(c, 12) + [make(c)], count=13)
    keys = admitted(result, raw)
    assert (CLIENT, c[12].donor_domain) not in keys and len(keys) == 11


# ---- node preorders --------------------------------------------------------------------------------------------

def test_distinct_preorders_admit_two_nodes_and_a_repeat_or_negative_admits_nothing() -> None:
    result, raw, _ = build(lambda c: [read_row(c[0], "r001", (3, 4))])
    assert [len(v) for v in admitted(result, raw).values()] == [2]
    for preorders in [(3, 3), (3, -1), (-2,)]:
        result, raw, _ = build(lambda c, p=preorders: [read_row(c[0], "r001", p)])
        assert admitted(result, raw) == {}, preorders


# ---- the result's policy, sample and snapshots -----------------------------------------------------------------

@pytest.mark.parametrize("fields", [
    {"policy_id": "donor-read-v0"}, {"policy_sha256": "0" * 64}, {"sample_sha256": "0" * 64}, {"sample_sha256": None},
])
def test_another_policy_or_sample_admits_nothing(fields: dict[str, Any]) -> None:
    result, raw, _ = one()
    assert admitted(changed(result, **fields), raw) == {}
    assert record.refused_rows(changed(result, **fields)) == ["r001"]


def test_snapshots_that_differ_from_raw_admit_nothing() -> None:
    result, raw, _ = one()
    other = copy.deepcopy(raw)
    other["client"]["donors"][0]["anchor"] = "not offered"
    assert admitted(result, other) == {}
    assert admitted(result, {**raw, "competitors": [{"domain": "x.example", "donors": []}]}) == {}
    assert admitted(result, {"client": {"domain": "other.example", "donors": raw["client"]["donors"]},
                             "competitors": []}) == {}


@pytest.mark.parametrize("make", [
    lambda r: changed(r, rows=5), lambda r: changed(r, rows=[5]), lambda r: changed(r, snapshots=5),
    lambda r: changed(r, snapshots=[(CLIENT, ("not json",))]), lambda r: changed(r, snapshots=[None]),
    lambda r: changed(r, policy_sha256=["x"]), lambda r: with_row(r, lambda row: row.update(j=[0])),
    lambda r: with_row(r, lambda row: row.update(nodes=5)), lambda r: with_row(r, lambda row: row["nodes"][0].update(preorder=[1])),
    lambda r: with_row(r, lambda row: row.update(capture_sha256=["x"])),
])
def test_malformed_data_raises_nothing_and_promotes_nothing(make: Any) -> None:
    result, raw, _ = one()
    tampered = make(result)
    assert record.admitted_page_evidence(tampered, raw) == ({}, 0)
    assert isinstance(record.refused_rows(tampered), list)
    assert record.admitted_page_evidence(result, [raw]) == ({}, 0)
