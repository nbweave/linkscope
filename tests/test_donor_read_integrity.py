# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 12.5 (Q5, root seq 394): sample and result integrity at
final admission (donor_reads_record.admitted_page_evidence). Written before the fix.

A not_attempted row extends a subject's selection limit only if its reason is in the closed set (host_cap,
run_reserve, donor_budget, request_cap, run_deadline) and it is itself a bound planner candidate (rank, donor_index,
donor_domain) of that subject, counted once. Admission also refuses duplicate or negative node preorders within a row
(distinct positions with the same href stay valid), a final_key that is not the row's context, a result whose policy
id/sha differ from POLICY or whose sample_sha256 differs from the one recomputed from its snapshots, snapshots whose
rows differ from the accepted raw.json donors, and any malformed or unhashable result data (nothing is promoted).

Fake clock and fake transport (tests/donor_read_session_fakes.py); the DOM reading runs in its real isolated
child (no network). A forged row is built from a GENUINE row of a real run of the very donor it names, so every
per-row check (capture, node ids, context hash, subject links) is satisfied and only the sample-level rule can
refuse it. Every wait is bounded.

Assumptions beyond the contract's names (listed in the falsifier's report):
- DonorReadResult is a dataclass (dataclasses.replace builds a tampered copy) with rows (dicts), snapshots
  [(domain, canonical JSON texts)], policy_id, policy_sha256 and sample_sha256;
- "nothing is promoted" for a result-level defect (policy, sample, snapshots, malformed data) is an empty mapping
  from admitted_page_evidence, with no exception raised, on a one-row result.
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable
from typing import Any

import pytest

from tests import donor_read_session_fakes as fakes
from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    Page,
    call_with_timeout,
    comment,
    donor,
    eligible_donors,
    field,
    html,
    new_session,
    offer,
    rows,
    start_and_bind,
)

C0 = 1000.0
CLIENT = "client.example"
HREF = "https://client.example/services"


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    return admitted_page_evidence(result, raw)[0]


def raw_of(donors: list[dict[str, Any]]) -> dict[str, Any]:
    return {"client": {"domain": CLIENT, "donors": donors}, "competitors": []}


def run_session(donors: list[dict[str, Any]], book: Book | None = None) -> Any:
    book = book or Book(FakeClock(C0), threads=1)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        return call_with_timeout(run.session.join, "join()", timeout=120.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)


def with_rows(result: Any, change: Callable[[list[dict[str, Any]]], None]) -> Any:
    found = copy.deepcopy([dict(r) for r in rows(result)])
    change(found)
    return dataclasses.replace(result, rows=found)


def genuine_row_of(donor_row: dict[str, Any]) -> dict[str, Any]:
    """The row of a real run that selected exactly this donor (its capture, nodes, final key and context hash)."""
    result = run_session([donor_row])
    only = dict(rows(result)[0])
    assert only["outcome"] == "read_whole", only["outcome"]
    return only


# ======================================================================================================================
# The selection limit
# ======================================================================================================================


@pytest.fixture(scope="module")
def thirteen() -> dict[str, Any]:
    """13 eligible donors of one subject: quota 12, so the 13th in the planner's order (rank 12) is never selected."""
    donors = eligible_donors("limit", 13)
    result = run_session(donors)
    selected = {field(r, "donor_domain") for r in rows(result)}
    order = fakes.ref_order(CLIENT, donors)
    unselected = donors[order[12]]
    assert len(selected) == 12 and unselected["root_name_source"] not in selected
    forged = genuine_row_of(unselected)  # a real read of the very donor that was never selected
    forged.update(j=0, subject=CLIENT, rank=12, donor_index=order[12], donor_domain=unselected["root_name_source"])
    return {"result": result, "donors": donors, "raw": raw_of(donors), "forged": forged, "key":
            (CLIENT, unselected["root_name_source"])}


def _forged(base: dict[str, Any], *extra: dict[str, Any]) -> Any:
    """The result with the forged rank-12 row (and any extra rows) appended under fresh ids."""
    def change(found: list[dict[str, Any]]) -> None:
        for item in (base["forged"], *extra):
            found.append({**copy.deepcopy(item), "id": f"r{len(found) + 1:03d}"})

    return with_rows(base["result"], change)


def test_the_genuine_twelve_are_admitted(thirteen: dict[str, Any]) -> None:
    """Control: the untouched result admits its twelve selected donors and not the thirteenth."""
    keys = set(admitted(thirteen["result"], thirteen["raw"]))
    assert len(keys) == 12 and thirteen["key"] not in keys


def test_a_fully_consistent_forged_rank_twelve_row_is_refused(thirteen: dict[str, Any]) -> None:
    keys = set(admitted(_forged(thirteen), thirteen["raw"]))
    assert thirteen["key"] not in keys and len(keys) == 12, keys


INVALID_DIAGNOSTICS: dict[str, dict[str, Any]] = {
    "made_up_reason_and_rank": {"j": 0, "rank": 99, "outcome": "not_attempted:made_up"},
    "closed_reason_but_no_such_candidate": {"j": 0, "rank": 99, "outcome": "not_attempted:host_cap"},
    "made_up_reason_on_a_real_candidate": {"j": 0, "rank": 12, "outcome": "not_attempted:made_up"},
    "an_attempted_outcome_in_disguise": {"j": 0, "rank": 99, "outcome": "unavailable:made_up"},
}


@pytest.mark.parametrize("name", sorted(INVALID_DIAGNOSTICS))
def test_an_invalid_diagnostic_row_never_extends_the_limit(thirteen: dict[str, Any], name: str) -> None:
    """Root's recipe: adding {id: r013, j: 0, rank: 99, outcome: not_attempted:made_up} made the forged rank-12 row
    admissible (the limit counted every not_attempted row)."""
    diagnostic = {"subject": CLIENT, "donor_index": None, "donor_domain": None, "nodes": [], "attempted": False,
                  **INVALID_DIAGNOSTICS[name]}
    result = _forged(thirteen, diagnostic)  # the forged row is r014, the diagnostic r015
    keys = set(admitted(result, thirteen["raw"]))
    assert thirteen["key"] not in keys, f"{name}: the forged row became admissible"
    assert len(keys) == 12, keys


def test_two_rows_claiming_rank_twelve_admit_nothing_for_it(thirteen: dict[str, Any]) -> None:
    """A bound not_attempted:host_cap row for rank 12 and a read row for the same rank: one (j, rank), two claims."""
    order = fakes.ref_order(CLIENT, thirteen["donors"])
    capped = {"id": "r013", "j": 0, "subject": CLIENT, "donor_index": order[12], "rank": 12,
              "donor_domain": thirteen["forged"]["donor_domain"], "outcome": "not_attempted:host_cap",
              "nodes": [], "attempted": False}
    result = with_rows(thirteen["result"], lambda found: found.extend(
        [capped, {**copy.deepcopy(thirteen["forged"]), "id": "r014"}]))
    assert thirteen["key"] not in set(admitted(result, thirteen["raw"]))


@pytest.fixture(scope="module")
def host_capped() -> dict[str, Any]:
    """A real host-cap substitution: three eligible donors on one host (the per-host cap is 2), ten on their own."""
    donors = [*eligible_donors("solo", 10), *[donor("shared-host.example", f"/p{i}") for i in range(3)]]
    result = run_session(donors)
    capped = [r for r in rows(result) if field(r, "outcome") == "not_attempted:host_cap"]
    assert len(capped) == 1, [field(r, "outcome") for r in rows(result)]
    assert max(field(r, "rank") for r in rows(result) if field(r, "outcome") == "read_whole") == 12, \
        "the cap did not promote the 13th candidate: the recipe does not exercise a substitution"
    return {"result": result, "raw": raw_of(donors), "capped": capped[0]}


def test_a_real_host_cap_substitution_still_admits_every_read_row(host_capped: dict[str, Any]) -> None:
    """Control: the host-cap row is a bound candidate with a closed reason; the promoted 12th-ranked read is real."""
    read = [r for r in rows(host_capped["result"]) if field(r, "outcome") == "read_whole"]
    keys = set(admitted(host_capped["result"], host_capped["raw"]))
    assert len(read) == 12 and keys == {(CLIENT, field(r, "donor_domain")) for r in read}, keys


# ======================================================================================================================
# Node preorders and the final key
# ======================================================================================================================


@pytest.fixture(scope="module")
def twin_nodes() -> dict[str, Any]:
    """One donor whose page holds two links with the same href: two nodes at distinct positions."""
    book = Book(FakeClock(C0), threads=1)
    donors = eligible_donors("twin", 1)
    book.pages[donors[0]["url_from"]] = Page(body=html(comment(HREF, "one") + comment(HREF, "two")))
    result = run_session(donors, book)
    nodes = field(rows(result)[0], "nodes")
    assert field(rows(result)[0], "outcome") == "read_whole" and len(nodes) == 2, nodes
    return {"result": result, "raw": raw_of(donors)}


def _renumber(row: dict[str, Any], index: int, preorder: int) -> None:
    node = row["nodes"][index]
    node.update(preorder=preorder, node_id=f"dom1:{row['capture_sha256']}:{preorder}")


def test_distinct_positions_with_the_same_href_admit(twin_nodes: dict[str, Any]) -> None:
    """Control for the two tests below."""
    mapping = admitted(twin_nodes["result"], twin_nodes["raw"])
    assert [len(items) for items in mapping.values()] == [2], mapping


def test_two_nodes_of_one_row_at_the_same_preorder_admit_nothing(twin_nodes: dict[str, Any]) -> None:
    result = with_rows(twin_nodes["result"], lambda found: _renumber(found[0], 1, found[0]["nodes"][0]["preorder"]))
    assert admitted(result, twin_nodes["raw"]) == {}


@pytest.mark.parametrize("preorder", [-1, -7])
def test_a_node_at_a_negative_preorder_admits_nothing(twin_nodes: dict[str, Any], preorder: int) -> None:
    result = with_rows(twin_nodes["result"], lambda found: _renumber(found[0], 1, preorder))
    assert admitted(result, twin_nodes["raw"]) == {}


@pytest.mark.parametrize("final_key", [None, 7, "", "not a key", "https://elsewhere.example/other"],
                         ids=["none", "int", "empty", "garbage", "another-url"])
def test_a_final_key_that_is_not_the_rows_context_admits_nothing(twin_nodes: dict[str, Any], final_key: Any) -> None:
    result = with_rows(twin_nodes["result"], lambda found: found[0].update(final_key=final_key))
    assert admitted(result, twin_nodes["raw"]) == {}


# ======================================================================================================================
# The result's own policy, sample and snapshots
# ======================================================================================================================


@pytest.fixture(scope="module")
def one() -> dict[str, Any]:
    donors = eligible_donors("single", 1)
    result = run_session(donors)
    assert field(rows(result)[0], "outcome") == "read_whole"
    return {"result": result, "donors": donors, "raw": raw_of(donors)}


def test_the_untampered_one_row_result_admits(one: dict[str, Any]) -> None:
    """Control for the tampered results below."""
    assert len(admitted(one["result"], one["raw"])) == 1


RESULT_CHANGES: dict[str, Callable[[Any], Any]] = {
    "policy_id": lambda r: dataclasses.replace(r, policy_id="donor-read-v0"),
    "policy_sha256": lambda r: dataclasses.replace(r, policy_sha256="0" * 64),
    "sample_sha256": lambda r: dataclasses.replace(r, sample_sha256="0" * 64),
    "sample_sha256_none": lambda r: dataclasses.replace(r, sample_sha256=None),
}


@pytest.mark.parametrize("name", sorted(RESULT_CHANGES))
def test_a_result_with_another_policy_or_sample_admits_nothing(one: dict[str, Any], name: str) -> None:
    assert admitted(RESULT_CHANGES[name](one["result"]), one["raw"]) == {}, name


def _snapshot_texts(result: Any, change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> Any:
    import json

    snapshots = []
    for domain, texts in result.snapshots:
        changed = change([json.loads(text) for text in texts])
        snapshots.append((domain, tuple(json.dumps(item, sort_keys=True, ensure_ascii=False) for item in changed)))
    return dataclasses.replace(result, snapshots=snapshots)


SNAPSHOT_CHANGES: dict[str, Callable[[list[dict[str, Any]]], list[dict[str, Any]]]] = {
    "a_field_of_a_donor_differs": lambda donors: [{**donors[0], "anchor": "not in raw.json"}, *donors[1:]],
    "an_ineligible_donor_added": lambda donors: [*donors, donor("spam.example", "/s", is_spam=True)],
}


@pytest.mark.parametrize("name", sorted(SNAPSHOT_CHANGES))
def test_snapshots_that_differ_from_the_accepted_raw_donors_admit_nothing(one: dict[str, Any], name: str) -> None:
    """The candidates and the sample hash are unchanged by these edits, so only a snapshot-vs-raw comparison can
    notice them."""
    result = _snapshot_texts(one["result"], SNAPSHOT_CHANGES[name])
    assert admitted(result, one["raw"]) == {}, name


# ======================================================================================================================
# Malformed or unhashable data: nothing escapes, nothing is promoted
# ======================================================================================================================

MALFORMED: dict[str, Callable[[Any], Any]] = {
    "j_unhashable": lambda r: with_rows(r, lambda f: f[0].update(j=[0])),
    "rank_unhashable": lambda r: with_rows(r, lambda f: f[0].update(rank={"x": 1})),
    "rank_text": lambda r: with_rows(r, lambda f: f[0].update(rank="0")),
    "nodes_not_a_list": lambda r: with_rows(r, lambda f: f[0].update(nodes=5)),
    "node_not_a_mapping": lambda r: with_rows(r, lambda f: f[0].update(nodes=[5])),
    "node_preorder_unhashable": lambda r: with_rows(r, lambda f: f[0]["nodes"][0].update(preorder=[1])),
    "capture_unhashable": lambda r: with_rows(r, lambda f: f[0].update(capture_sha256=["x"])),
    "rows_not_a_list": lambda r: dataclasses.replace(r, rows=5),
    "row_not_a_mapping": lambda r: dataclasses.replace(r, rows=[5]),
    "snapshots_not_json": lambda r: dataclasses.replace(r, snapshots=[(CLIENT, ("not json",))]),
    "snapshot_not_a_pair": lambda r: dataclasses.replace(r, snapshots=[5]),
    "snapshot_texts_not_texts": lambda r: dataclasses.replace(r, snapshots=[(CLIENT, (7,))]),
    "snapshots_not_a_list": lambda r: dataclasses.replace(r, snapshots=5),
    "policy_sha256_unhashable": lambda r: dataclasses.replace(r, policy_sha256=["x"]),
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_malformed_result_data_raises_nothing_and_promotes_nothing(one: dict[str, Any], name: str) -> None:
    result = MALFORMED[name](one["result"])
    try:
        mapping = admitted(result, one["raw"])
    except Exception as error:  # noqa: BLE001 - the contract: no exception escapes
        pytest.fail(f"{name}: {type(error).__name__} escaped admitted_page_evidence: {error}")
    assert mapping == {}, name
