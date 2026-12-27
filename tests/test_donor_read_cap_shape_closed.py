# -*- coding: utf-8 -*-
# ruff: noqa: F811, F401
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 15.3: wrongly shaped `nodes` is structural malformation.
A not_attempted:* or unavailable:* row whose nodes is not exactly an empty list, and any read_* row whose nodes is not
a list, make the whole result malformed (12.5): admitted_page_evidence promotes nothing, refused_rows names every
read_whole row of the result (its refusal shape for an unsound result) and neither raises. A hashable but
semantically invalid cap (invalid id, a reused id, attempted True) stays zero extension with 35 admitted. A row id is
checked as a str, never coerced with str(). Written before the fix; the receipt fixtures come from the sha-pinned
test_donor_read_cap_shape.py.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.donor_read_session_fakes import field, rows
from tests.test_donor_read_cap_shape import admitted, mutated, receipt, record


def failed_closed(receipt: dict[str, Any], result: Any) -> None:
    """Nothing promoted, no exception, and every read_whole row of the result is counted as refused."""
    try:
        mapping, dropped = record().admitted_page_evidence(result, receipt["raw"])
        refused = record().refused_rows(result)
    except Exception as error:  # noqa: BLE001
        pytest.fail(f"{type(error).__name__} escaped: {error}")
    reads = [str(field(r, "id", "")) for r in rows(result) if field(r, "outcome", None) == "read_whole"]
    assert reads, "the receipt has read rows"
    assert (mapping, dropped) == ({}, 0), len(mapping)
    assert refused == reads, refused


# ---- clause 2: the cap's nodes ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("nodes", [5, "abc", {"x": 1}, {}, "", 0, None, [5], [[]], [{"node_id": "dom1:x:1"}]],
                         ids=["int", "text", "dict", "empty-dict", "empty-text", "zero", "none", "list-int",
                              "list-list", "list-node"])
def test_a_cap_whose_nodes_are_not_an_empty_list_fails_closed(receipt: dict[str, Any], nodes: Any) -> None:
    failed_closed(receipt, mutated(receipt, lambda f: f[receipt["cap"]].update(nodes=nodes)))


# ---- clause 3: an unavailable supporter ---------------------------------------------------------------------------------


@pytest.mark.parametrize("nodes", [5, {}, "", [5], [{"node_id": "dom1:x:1"}]],
                         ids=["int", "empty-dict", "empty-text", "list-int", "list-node"])
def test_an_unavailable_supporter_whose_nodes_are_not_an_empty_list_fails_closed(
        receipt: dict[str, Any], nodes: Any) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        found[receipt["supporters"][0]].update(outcome="unavailable:http_error", attempted=True, nodes=nodes)

    failed_closed(receipt, mutated(receipt, change))


# ---- clause 4: a read row whose nodes are not a list --------------------------------------------------------------------


@pytest.mark.parametrize("nodes", [None, {}, 0, "", 5], ids=["none", "dict", "zero", "empty-text", "int"])
def test_a_read_row_whose_nodes_are_not_a_list_fails_closed(receipt: dict[str, Any], nodes: Any) -> None:
    failed_closed(receipt, mutated(receipt, lambda f: f[receipt["supporters"][0]].update(nodes=nodes)))


# ---- clause 5: controls -------------------------------------------------------------------------------------------------


def test_control_the_native_cap_keeps_the_exact_counts(receipt: dict[str, Any]) -> None:
    assert receipt["counts"] == (1, 37, 36, 39), receipt["counts"]


@pytest.mark.parametrize("how", ["bad-id", "attempted", "reused-id"])
def test_control_a_hashable_semantically_invalid_cap_is_zero_extension_not_fail_closed(
        receipt: dict[str, Any], how: str) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        cap = found[receipt["cap"]]
        if how == "bad-id":
            cap["id"] = "x1"
        elif how == "attempted":
            cap["attempted"] = True
        else:
            cap["id"] = found[0]["id"]

    mapping = admitted(mutated(receipt, change), receipt["raw"])
    assert receipt["key"] not in mapping, "the replacement was promoted"
    assert len(mapping) == 35 and set(mapping) == receipt["before"] - {receipt["key"]}, len(mapping)


# ---- clause 6: an id is checked as a str, never coerced -------------------------------------------------------------------


class ProducerLooking:
    """Not a str; its str() is the producer form of the id it replaces."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


def test_a_read_row_whose_id_is_not_a_str_is_not_admitted_even_if_its_str_is_the_producer_form(
        receipt: dict[str, Any]) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        row = next(r for r in found if (r["subject"], r["donor_domain"]) == receipt["key"])
        assert row["outcome"] == "read_whole"
        row["id"] = ProducerLooking(row["id"])

    mapping = admitted(mutated(receipt, change), receipt["raw"])
    assert receipt["key"] not in mapping, "a non-str id was coerced with str()"
