# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 15 (root recheck 4): a host_cap diagnostic's structure is
validated before it can add any credit. The producer's native shape of a not-attempted row
(DonorReadSession._new_row_locked) is: id "rNNN" (len(rows) + 1, zero-padded to three digits), attempted False,
nodes [] (an empty list). An invalid id, an id reused by another row, attempted True, or nodes that are not exactly an
empty list (5, a string, a non-empty list, a dict) extends nothing. Structurally malformed global data (unhashable or
wrongly typed fields the walk depends on) promotes nothing; a hashable but semantically invalid cap gives zero
extension and leaves unrelated valid rows admitted. The same shape rules hold for read and unavailable supporter rows
where the same helper consumes them. Written before the fix.

Root's reproduction: the genuine joined receipt of three subjects with one shared donor each (1 host_cap row, 37 rows,
36 admitted, 39 classified); its genuine cap row mutated from nodes [] to nodes 5 still admitted the replacement.
Real sessions (fake clock and transport, real isolated DOM parses, no network); every mutation is on a deep copy.

Assumptions beyond the contract's names (listed in the falsifier's report):
- for wrongly typed `nodes` (5, a string, a dict) the contract allows either failing closed (nothing admitted) or
  admitting every unrelated valid row; the tests accept exactly those two outcomes and require the replacement refused;
- for a hashable semantically invalid cap (invalid id, attempted True) exactly the replacement is lost (35 admitted);
- a supporter whose id is reused by another row does not support.
"""

from __future__ import annotations

import copy
import dataclasses
from typing import Any

import pytest

from tests.donor_read_session_fakes import Book, FakeClock, Page, comment, donor, eligible_donors, field, html
from tests.donor_read_session_fakes import rows, run_wave

DOMAINS = ["client.example", "rival-one.example", "rival-two.example"]
SHARED = "shared-review.example"


def record() -> Any:
    from linkscope.pipeline import donor_reads_record

    return donor_reads_record


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    return record().admitted_page_evidence(result, raw)[0]


@pytest.fixture(scope="module")
def receipt() -> dict[str, Any]:
    """Root's positive receipt: the shared donor is in every subject's selection, one host_cap row results."""
    from linkscope.modules.classify import classify
    from linkscope.pipeline.donor_read_plan import eligible_order

    for suffix in range(30):
        profiles = [[donor(SHARED, path=f"/p{suffix}"), *eligible_donors(f"positive{j}", 12)] for j in range(3)]
        if all(next(c.rank for c in eligible_order(d, j, ds)[0] if c.donor_domain == SHARED) < 12
               for j, (d, ds) in enumerate(zip(DOMAINS, profiles))):
            break
    else:
        raise AssertionError("bounded fixture generation failed")
    shared = html("".join(comment(f"https://{d}/services") for d in DOMAINS))
    book = Book(FakeClock(1000.0), threads=1)
    for domain, donors in zip(DOMAINS, profiles):
        for row in donors:
            book.pages[row["url_from"]] = Page(body=shared if row["root_name_source"] == SHARED
                                               else html(comment(f"https://{domain}/services")))
    result, _run = run_wave(book, list(zip(DOMAINS, profiles)))
    raw = {"client": {"domain": DOMAINS[0], "donors": profiles[0]},
           "competitors": [{"domain": d, "donors": ds} for d, ds in zip(DOMAINS[1:], profiles[1:])]}
    mapping = admitted(result, raw)
    counts = (sum(field(r, "outcome") == "not_attempted:host_cap" for r in rows(result)), len(rows(result)),
              len(mapping), len(classify(raw, produced_at="frozen", page_evidence=mapping)["donors"]))
    cap = next(i for i, r in enumerate(rows(result)) if field(r, "outcome") == "not_attempted:host_cap")
    j = rows(result)[cap]["j"]
    replacement = eligible_order(DOMAINS[j], j, profiles[j])[0][12]
    return {"result": result, "raw": raw, "before": set(mapping), "counts": counts, "cap": cap,
            "key": (DOMAINS[j], replacement.donor_domain),
            "supporters": [i for i, r in enumerate(rows(result)) if i < cap and r["donor_domain"] == SHARED
                           and r["outcome"] == "read_whole"]}


def mutated(receipt: dict[str, Any], change: Any) -> Any:
    found = copy.deepcopy([dict(r) for r in rows(receipt["result"])])
    change(found)
    return dataclasses.replace(receipt["result"], rows=found)


def lost_only_the_replacement(receipt: dict[str, Any], result: Any) -> None:
    mapping = admitted(result, receipt["raw"])
    assert receipt["key"] not in mapping, "the replacement was promoted"
    assert set(mapping) == receipt["before"] - {receipt["key"]}, len(mapping)


def lost_the_replacement_or_everything(receipt: dict[str, Any], result: Any) -> None:
    mapping = admitted(result, receipt["raw"])
    assert receipt["key"] not in mapping, "the replacement was promoted"
    assert set(mapping) in (set(), receipt["before"] - {receipt["key"]}), len(mapping)


# ---- controls ---------------------------------------------------------------------------------------------------------


def test_the_native_empty_nodes_cap_with_a_correct_id_keeps_the_exact_control(receipt: dict[str, Any]) -> None:
    """Control: 1 host_cap row, 37 rows, 36 admitted, 39 classified; the cap has the producer's native shape."""
    cap = rows(receipt["result"])[receipt["cap"]]
    assert (cap["attempted"], cap["nodes"], cap["id"]) == (False, [], cap["id"]) and cap["id"].startswith("r")
    assert receipt["counts"] == (1, 37, 36, 39), receipt["counts"]
    assert receipt["key"] in receipt["before"]


def test_a_supporter_that_ended_unavailable_after_dispatch_still_supports(receipt: dict[str, Any]) -> None:
    """Control: the native unavailable shape (attempted True, nodes [], a valid id) is still a dispatched row."""
    def change(found: list[dict[str, Any]]) -> None:
        found[receipt["supporters"][0]].update(outcome="unavailable:http_error", nodes=[], dom_complete=None)

    mapping = admitted(mutated(receipt, change), receipt["raw"])
    assert receipt["key"] in mapping and len(mapping) == 35, len(mapping)


# ---- the cap's own structure ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["r23", "x023", "", "r023x", "R023", " r023", 7, None],
                         ids=["short", "prefix", "empty", "suffix", "upper", "space", "int", "none"])
def test_a_cap_with_an_invalid_id_extends_nothing(receipt: dict[str, Any], bad: Any) -> None:
    lost_only_the_replacement(receipt, mutated(receipt, lambda f: f[receipt["cap"]].update(id=bad)))


def test_a_cap_whose_id_another_row_uses_extends_nothing(receipt: dict[str, Any]) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        found[receipt["cap"]]["id"] = found[0]["id"]

    result = mutated(receipt, change)
    mapping = admitted(result, receipt["raw"])
    assert receipt["key"] not in mapping, "the replacement was promoted"


def test_a_cap_that_claims_to_have_been_attempted_extends_nothing(receipt: dict[str, Any]) -> None:
    lost_only_the_replacement(receipt, mutated(receipt, lambda f: f[receipt["cap"]].update(attempted=True)))


@pytest.mark.parametrize("nodes", [5, "abc", {"x": 1}, {}, "", 0],
                         ids=["int", "text", "dict", "empty-dict", "empty-text", "zero"])
def test_a_cap_with_nodes_that_are_not_an_empty_list_extends_nothing(receipt: dict[str, Any], nodes: Any) -> None:
    """Root's reproduction (nodes 5) and its variants: wrongly typed nodes are malformed result data."""
    lost_the_replacement_or_everything(receipt, mutated(receipt, lambda f: f[receipt["cap"]].update(nodes=nodes)))


@pytest.mark.parametrize("nodes", [[{"node_id": "dom1:x:1"}], [5], [[]]], ids=["a-node", "an-int", "a-list"])
def test_a_cap_carrying_nodes_extends_nothing(receipt: dict[str, Any], nodes: Any) -> None:
    lost_the_replacement_or_everything(receipt, mutated(receipt, lambda f: f[receipt["cap"]].update(nodes=nodes)))


# ---- structurally malformed global data -------------------------------------------------------------------------------


@pytest.mark.parametrize("field_name, value", [("j", [0]), ("rank", {"x": 1}), ("id", ["r023"]), ("subject", ["s"]),
                                               ("donor_domain", {"d": 1}), ("outcome", ["not_attempted:host_cap"])],
                         ids=["j-list", "rank-dict", "id-list", "subject-list", "domain-dict", "outcome-list"])
def test_an_unhashable_field_of_the_cap_never_lets_it_extend_anything(
        receipt: dict[str, Any], field_name: str, value: Any) -> None:
    """Fail closed (nothing promoted) or drop only the cap's credit: never an exception, never the replacement."""
    result = mutated(receipt, lambda f: f[receipt["cap"]].update({field_name: value}))
    try:
        mapping = admitted(result, receipt["raw"])
    except Exception as error:  # noqa: BLE001
        pytest.fail(f"{type(error).__name__} escaped admission: {error}")
    assert receipt["key"] not in mapping
    assert set(mapping) in (set(), receipt["before"] - {receipt["key"]})


# ---- supporter rows: the same shape rules ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["r23", "", None, 7], ids=["short", "empty", "none", "int"])
def test_a_read_supporter_with_an_invalid_id_does_not_support(receipt: dict[str, Any], bad: Any) -> None:
    result = mutated(receipt, lambda f: f[receipt["supporters"][0]].update(id=bad))
    assert receipt["key"] not in admitted(result, receipt["raw"])


@pytest.mark.parametrize("which", ["read", "unavailable"])
def test_a_supporter_whose_id_another_row_uses_does_not_support(receipt: dict[str, Any], which: str) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        if which == "unavailable":
            found[receipt["supporters"][0]].update(outcome="unavailable:http_error", nodes=[], dom_complete=None)
        found[receipt["supporters"][0]]["id"] = found[0]["id"] if receipt["supporters"][0] != 0 else found[1]["id"]

    assert receipt["key"] not in admitted(mutated(receipt, change), receipt["raw"])


@pytest.mark.parametrize("nodes", [5, "abc", {"x": 1}, {}, "", [{"node_id": "dom1:x:1"}], [5]],
                         ids=["int", "text", "dict", "empty-dict", "empty-text", "a-node", "an-int"])
def test_an_unavailable_supporter_must_have_the_native_empty_list_of_nodes(receipt: dict[str, Any],
                                                                          nodes: Any) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        found[receipt["supporters"][0]].update(outcome="unavailable:http_error", nodes=nodes, dom_complete=None)

    assert receipt["key"] not in admitted(mutated(receipt, change), receipt["raw"])


@pytest.mark.parametrize("nodes", [5, "abc", {"x": 1}, [5]], ids=["int", "text", "dict", "an-int"])
def test_a_read_supporter_with_wrongly_typed_nodes_does_not_support(receipt: dict[str, Any], nodes: Any) -> None:
    result = mutated(receipt, lambda f: f[receipt["supporters"][0]].update(nodes=nodes))
    try:
        mapping = admitted(result, receipt["raw"])
    except Exception as error:  # noqa: BLE001
        pytest.fail(f"{type(error).__name__} escaped admission: {error}")
    assert receipt["key"] not in mapping
