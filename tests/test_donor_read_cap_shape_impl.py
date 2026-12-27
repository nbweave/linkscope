# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004 section 15.1: a host_cap diagnostic (and a supporter row)
must have the producer's native shape before it adds any credit. Synthetic one-subject results (helpers of
test_donor_read_integrity_impl; the falsifier covers real sessions): a hashable invalid cap extends nothing and leaves
the unrelated valid rows admitted; unhashable data fails closed.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_donor_read_integrity_impl import (  # noqa: F401 - _offline is the autouse socket guard
    CLIENT, _offline, admitted, build, hosted, planned)
from linkscope.pipeline.donor_reads_record import refused_rows


def world() -> tuple[Any, dict[str, Any], list[Any]]:
    """12 reads and one host_cap at rank 10 (two dispatched reads of its host before it); rank 12 is the replacement."""
    return build(lambda c: planned(c), found=hosted(10, (3,)))


def mutate(result: Any, which: str, **changes: Any) -> Any:
    """A copy of the result with the first row of ``which`` ('cap', 'support' or 'unavailable') changed."""
    found = copy.deepcopy(result.rows)
    cap = next(i for i, r in enumerate(found) if r["outcome"] == "not_attempted:host_cap")
    support = next(i for i, r in enumerate(found) if r["donor_domain"].startswith("shared-0-") and i != cap)
    index = cap if which == "cap" else support
    found[index].update(changes)
    return SimpleNamespace(**{**vars(result), "rows": found})


def replacement(c: list[Any]) -> tuple[str, str]:
    return CLIENT, c[12].donor_domain


def test_the_native_cap_extends_and_unrelated_rows_stay() -> None:
    result, raw, c = world()
    assert len(admitted(result, raw)) == 12 and replacement(c) in admitted(result, raw)


@pytest.mark.parametrize("changes", [
    {"id": "r23"}, {"id": "x023"}, {"id": 7}, {"id": None}, {"attempted": True}, {"attempted": 0}, {"attempted": None},
], ids=lambda c: str(c))
def test_a_cap_without_the_native_shape_extends_nothing(changes: dict[str, Any]) -> None:
    result, raw, c = world()
    keys = admitted(mutate(result, "cap", **changes), raw)
    assert replacement(c) not in keys and len(keys) in (0, 11)


@pytest.mark.parametrize("which", ["cap", "support"])
@pytest.mark.parametrize("nodes", [5, "abc", {}, 0, None, [{"node_id": "x"}], [5]], ids=str)
def test_wrongly_shaped_nodes_on_a_not_attempted_row_make_the_result_malformed(which: str, nodes: Any) -> None:
    result, raw, c = world()
    changes = {"nodes": nodes} if which == "cap" else {"outcome": "not_attempted:request_cap", "nodes": nodes}
    bad = mutate(result, which, **changes)
    assert admitted(bad, raw) == {} and refused_rows(bad)


@pytest.mark.parametrize("outcome", ["unavailable:http_error", "read_whole", "read_partial"])
@pytest.mark.parametrize("nodes", [5, "abc", {}, 0, None], ids=str)
def test_a_non_list_nodes_on_any_row_makes_the_result_malformed(outcome: str, nodes: Any) -> None:
    result, raw, c = world()
    bad = mutate(result, "support", outcome=outcome, nodes=nodes)
    assert admitted(bad, raw) == {}
    assert refused_rows(bad) == [r["id"] for r in bad.rows if r["outcome"] == "read_whole"]


def test_a_row_id_is_never_coerced_to_text() -> None:
    class Spelled:
        def __str__(self) -> str:
            return "r999"

    result, raw, c = world()
    keys = admitted(mutate(result, "support", id=Spelled()), raw)
    assert replacement(c) not in keys and len(keys) == 10


def test_a_cap_whose_id_another_row_uses_extends_nothing() -> None:
    result, raw, c = world()
    reused = result.rows[0]["id"]
    keys = admitted(mutate(result, "cap", id=reused), raw)
    assert replacement(c) not in keys


@pytest.mark.parametrize("changes", [{"id": "r23"}, {"id": 7}, {"id": "r002"}], ids=["short", "int", "reused"])
def test_a_supporter_without_a_native_unique_id_does_not_support(changes: dict[str, Any]) -> None:
    result, raw, c = world()
    keys = admitted(mutate(result, "support", **changes), raw)
    assert replacement(c) not in keys


@pytest.mark.parametrize("nodes", [5, "abc", {}, [5], [{"node_id": "x"}]], ids=["int", "text", "dict", "an-int", "a-node"])
def test_an_unavailable_supporter_needs_nodes_exactly_an_empty_list(nodes: Any) -> None:
    result, raw, c = world()
    keys = admitted(mutate(result, "support", outcome="unavailable:http_error", nodes=nodes), raw)
    assert replacement(c) not in keys


def test_an_unavailable_supporter_with_the_native_shape_still_supports() -> None:
    result, raw, c = world()
    keys = admitted(mutate(result, "support", outcome="unavailable:http_error", nodes=[]), raw)
    assert replacement(c) in keys


def remaining(result: Any, raw: dict[str, Any], c: list[Any], which: str) -> set[Any]:
    """The admitted keys a changed row must leave: the unmodified baseline minus the replacement, and for a changed
    supporter minus that supporter's own key."""
    expected = set(admitted(result, raw)) - {replacement(c)}
    if which == "support":
        own = next(r for r in result.rows if r["donor_domain"].startswith("shared-0-"))
        expected -= {(CLIENT, own["donor_domain"])}
    return expected


@pytest.mark.parametrize("nodes", [None, {}, 0, ""], ids=["none", "dict", "zero", "empty-text"])
def test_a_read_supporter_with_non_list_nodes_fails_closed(nodes: Any) -> None:
    result, raw, c = world()
    bad = mutate(result, "support", nodes=nodes)
    assert admitted(bad, raw) == {} and refused_rows(bad)


def test_a_read_supporter_with_list_nodes_still_supports() -> None:
    result, raw, c = world()
    support = next(r for r in result.rows if r["donor_domain"].startswith("shared-0-")
                   and r["outcome"] != "not_attempted:host_cap")
    keys = admitted(mutate(result, "support", nodes=list(support["nodes"])), raw)
    assert replacement(c) in keys


@pytest.mark.parametrize("which", ["cap", "support"])
def test_an_arabic_indic_digit_id_extends_nothing(which: str) -> None:
    result, raw, c = world()
    keys = admitted(mutate(result, which, id="r٠٢٣"), raw)
    assert replacement(c) not in keys and set(keys) == remaining(result, raw, c, which)
    assert len(keys) == (11 if which == "cap" else 10)
