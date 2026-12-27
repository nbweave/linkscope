# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 11.6 (B3, root seq 390): a row's reading is bound to
the bytes fetched for that row, and final admission (donor_reads_record.admitted_page_evidence) independently
validates every row against the result before any category is admitted. Written before the fix.

Fake clock and fake transport (tests/donor_read_session_fakes.py); the real DOM reading runs in its isolated
child (no network). Every wait is bounded.

Assumptions beyond the rules (listed in the falsifier's report):
- A reading that does not match its row's bytes (capture, node ids, subject-host link keys, closed verdict/scope)
  leaves the row with some "unavailable:<reason>" outcome and no nodes; the exact reason string is not pinned.
- admitted_page_evidence(result, raw) validates against the result itself (its rows, snapshots, POLICY): a row that
  fails validation contributes no key; the other rows of the same result stay admitted.
- DonorReadResult is a dataclass, so a test can build a tampered copy with dataclasses.replace.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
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
    eligible_donors,
    field,
    html,
    new_session,
    offer,
    rows,
    start_and_bind,
)

C0 = 1000.0
CLIENT, RIVAL = "client.example", "rival.example"
ADMITTED = ("admitted:whole", "admitted:partial")


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    mapping, _dropped = admitted_page_evidence(result, raw)
    return mapping


def raw_of(subjects: list[tuple[str, list[dict[str, Any]]]]) -> dict[str, Any]:
    (client, donors), *rivals = subjects
    return {"client": {"domain": client, "donors": donors},
            "competitors": [{"domain": d, "donors": rs} for d, rs in rivals]}


def run_session(subjects: list[tuple[str, list[dict[str, Any]]]], book: Book) -> tuple[Any, Any]:
    run = new_session(book, [d for d, _ in subjects], reserve_s=30.0)
    start_and_bind(run)
    for j, (_domain, donors) in enumerate(subjects):
        offer(run, j, donors)
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    return result, run


def by_donor(result: Any) -> dict[str, Any]:
    return {field(r, "donor_domain"): r for r in rows(result)}


# ======================================================================================================================
# The session binds a reading to its own row's bytes
# ======================================================================================================================


def test_a_cached_reader_never_moves_one_pages_reading_onto_another_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """seq 390 recipe: Book.reader caches the first real DOM result; the client's donor-a has a comment link, the
    rival's donor-b is blank. Today both become crowd; the stale second reading must fail closed."""
    monkeypatch.delitem(fakes._TEMPLATE, "reading", raising=False)  # the first read of this test is cached
    clock = FakeClock(C0)
    book = Book(clock, threads=1, stale_reader=True)  # the cached reading is handed out unchanged
    a = fakes.donor("donor-a.example", "/post", url_to="https://client.example/services")
    b = fakes.donor("donor-b.example", "/post", url_to="https://rival.example/services")
    book.pages[a["url_from"]] = Page(body=html(comment("https://client.example/services")))
    book.pages[b["url_from"]] = Page(body=html("<p>nothing here</p>"))
    subjects = [(CLIENT, [a]), (RIVAL, [b])]
    result, _run = run_session(subjects, book)
    found = by_donor(result)
    assert field(found["donor-a.example"], "outcome") == "read_whole"  # the first, genuine reading
    stale = found["donor-b.example"]
    assert str(field(stale, "outcome")).startswith("unavailable:"), field(stale, "outcome")
    assert field(stale, "nodes", []) == []
    assert field(stale, "capture_sha256", None) in (None, hashlib.sha256(html("<p>nothing here</p>")).hexdigest())
    assert set(admitted(result, raw_of(subjects))) == {(CLIENT, "donor-a.example")}


def _reader_returning(tamper: Callable[[dict[str, Any]], None]) -> Callable[..., Any]:
    from linkscope.pagereads import dom_reading

    def reader(*args: Any, **kwargs: Any) -> Any:
        reading = copy.deepcopy(dom_reading.read_whole_document(*args, **kwargs))
        tamper(reading)
        return reading

    return reader


def _first_node(reading: dict[str, Any]) -> dict[str, Any]:
    assert reading["nodes"], reading
    return reading["nodes"][0]


TAMPERS: dict[str, Callable[[dict[str, Any]], None]] = {
    "capture_of_other_bytes": lambda r: r.update(capture_sha256="0" * 64),
    "foreign_node_id": lambda r: _first_node(r).update(node_id="dom1:" + "f" * 64 + ":5"),
    "unrelated_link_key": lambda r: _first_node(r).update(link_key="https://unrelated.example/services"),
    "open_admitted_verdict": lambda r: _first_node(r).update(verdict="admitted:anything"),
    "scope_outside_the_closed_set": lambda r: _first_node(r).update(scope="sitewide"),
}


@pytest.mark.parametrize("tamper", sorted(TAMPERS))
def test_a_reading_that_does_not_match_its_rows_bytes_admits_nothing(tamper: str) -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    donors = eligible_donors("bind", 1)
    book.pages[donors[0]["url_from"]] = Page(body=html(comment("https://client.example/services")))
    book.reader = _reader_returning(TAMPERS[tamper])  # type: ignore[method-assign]  # the session's `reader` (5.1)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    row = rows(result)[0]
    assert str(field(row, "outcome")).startswith("unavailable:"), (field(row, "outcome"), field(row, "nodes"))
    assert field(row, "nodes", []) == []
    assert admitted(result, raw_of([(CLIENT, donors)])) == {}


def test_an_untampered_injected_reader_is_still_admitted() -> None:
    """Control for the test above: the same path without tampering admits the donor."""
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    donors = eligible_donors("bind", 1)
    book.pages[donors[0]["url_from"]] = Page(body=html(comment("https://client.example/services")))
    book.reader = _reader_returning(lambda r: None)  # type: ignore[method-assign]
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    assert field(rows(result)[0], "outcome") == "read_whole"
    assert set(admitted(result, raw_of([(CLIENT, donors)]))) == {(CLIENT, donors[0]["root_name_source"])}


# ======================================================================================================================
# Final admission validates every row against the result
# ======================================================================================================================


@pytest.fixture(scope="module")
def sample() -> dict[str, Any]:
    """seq 390 recipe: eligible_donors('sample-review', 13) for one subject: 12 selected, the 13th never."""
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    book.passthrough = True  # every page read by the real read_whole_document
    donors = eligible_donors("sample-review", 13)
    result, _run = run_session([(CLIENT, donors)], book)
    selected = {field(r, "donor_domain") for r in rows(result)}
    unselected = [d["root_name_source"] for d in donors if d["root_name_source"] not in selected]
    assert len(selected) == 12 and len(unselected) == 1, (selected, unselected)
    assert {field(r, "outcome") for r in rows(result)} == {"read_whole"}
    return {"result": result, "donors": donors, "raw": raw_of([(CLIENT, donors)]), "unselected": unselected[0]}


def _tampered(sample: dict[str, Any], change: Callable[[list[dict[str, Any]]], None]) -> Any:
    tampered_rows = copy.deepcopy([dict(r) for r in rows(sample["result"])])
    change(tampered_rows)
    return dataclasses.replace(sample["result"], rows=tampered_rows)


def test_the_untampered_sample_admits_its_twelve_selected_donors(sample: dict[str, Any]) -> None:
    keys = set(admitted(sample["result"], sample["raw"]))
    assert len(keys) == 12 and (CLIENT, sample["unselected"]) not in keys


def test_a_copied_row_naming_the_unselected_donor_admits_nothing_for_it(sample: dict[str, Any]) -> None:
    def change(found: list[dict[str, Any]]) -> None:
        copied = copy.deepcopy(found[0])
        copied.update(id=f"r{len(found) + 1:03d}", donor_domain=sample["unselected"])
        found.append(copied)

    keys = set(admitted(_tampered(sample, change), sample["raw"]))
    assert (CLIENT, sample["unselected"]) not in keys, keys


ROW_TAMPERS: dict[str, Callable[[dict[str, Any]], None]] = {
    "foreign_capture_in_node_id": lambda r: r["nodes"][0].update(node_id="dom1:foreign_sha:5"),
    "unrelated_link_key": lambda r: r["nodes"][0].update(link_key="https://unrelated.example/x"),
    "j_index_rank_out_of_range": lambda r: r.update(j=99, donor_index=999, rank=999),
    "donor_index_of_another_candidate": lambda r: r.update(donor_index=(r["donor_index"] + 1) % 13),
    "open_admitted_verdict": lambda r: r["nodes"][0].update(verdict="admitted:anything"),
    "scope_outside_the_closed_set": lambda r: r["nodes"][0].update(scope="everywhere"),
    "capture_not_the_node_ids": lambda r: r.update(capture_sha256="0" * 64),
    "row_id_format": lambda r: r.update(id="row-one"),
    "subject_not_the_approved_subject_j": lambda r: r.update(subject=RIVAL),
}


@pytest.mark.parametrize("tamper", sorted(ROW_TAMPERS))
def test_a_row_failing_validation_admits_no_category(sample: dict[str, Any], tamper: str) -> None:
    target = rows(sample["result"])[0]
    victim = field(target, "donor_domain")

    def change(found: list[dict[str, Any]]) -> None:
        ROW_TAMPERS[tamper](found[0])

    keys = set(admitted(_tampered(sample, change), sample["raw"]))
    assert (CLIENT, victim) not in keys, f"{tamper}: the tampered row was admitted"
    assert len(keys) == 11, keys  # every other row is still admitted


def test_duplicate_links_with_the_same_href_stay_distinct_admitted_nodes() -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    book.passthrough = True
    donors = eligible_donors("dup", 1)
    href = "https://client.example/services"
    book.pages[donors[0]["url_from"]] = Page(body=html(comment(href, "one") + comment(href, "two")))
    result, _run = run_session([(CLIENT, donors)], book)
    row = rows(result)[0]
    nodes = field(row, "nodes")
    assert field(row, "outcome") == "read_whole" and len(nodes) == 2, nodes
    assert len({n["node_id"] for n in nodes}) == 2 and all(n["verdict"] in ADMITTED for n in nodes)
    mapping = admitted(result, raw_of([(CLIENT, donors)]))
    assert len(mapping[(CLIENT, donors[0]["root_name_source"])]) == 2, mapping


# ======================================================================================================================
# Follow-up mutations (coordinator): the capture must be this row's bytes; the quota bounds a forged row
# ======================================================================================================================


def test_a_self_consistent_reading_of_another_page_of_the_same_subject_is_refused() -> None:
    """Every node id matches the reading's own capture and every link is on the right subject, but the capture is
    the sha256 of a different page: only the capture == sha256(fetched body) check can refuse it."""
    from linkscope.pagereads import dom_reading

    other = html(comment("https://client.example/services") + "<p>another page of the same site</p>")

    def other_pages_reading(body: bytes, *args: Any, **kwargs: Any) -> Any:
        assert body != other
        return dom_reading.read_whole_document(other, *args, **kwargs)

    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    donors = eligible_donors("other-page", 1)
    book.pages[donors[0]["url_from"]] = Page(body=html(comment("https://client.example/services")))
    book.reader = other_pages_reading  # type: ignore[method-assign]
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    row = rows(result)[0]
    assert str(field(row, "outcome")).startswith("unavailable:"), (field(row, "outcome"), field(row, "nodes"))
    assert field(row, "nodes", []) == []
    assert admitted(result, raw_of([(CLIENT, donors)])) == {}


def test_a_fully_consistent_forged_row_for_the_unselected_candidate_admits_nothing(sample: dict[str, Any]) -> None:
    """The 13th eligible candidate (quota 12) with its own correct rank 12, donor index and domain and a valid
    capture/nodes: only the quota limit refuses it."""
    order = fakes.ref_order(CLIENT, sample["donors"])
    index = order[12]
    forged_donor = sample["donors"][index]
    assert forged_donor["root_name_source"] == sample["unselected"]

    def change(found: list[dict[str, Any]]) -> None:
        forged = copy.deepcopy(found[0])  # a genuine capture and nodes on the subject
        forged.update(id=f"r{len(found) + 1:03d}", j=0, subject=CLIENT, rank=12, donor_index=index,
                      donor_domain=forged_donor["root_name_source"])
        found.append(forged)

    keys = set(admitted(_tampered(sample, change), sample["raw"]))
    assert (CLIENT, sample["unselected"]) not in keys, keys
    assert len(keys) == 12, keys  # the twelve selected rows stay admitted


def test_two_rows_claiming_the_same_rank_admit_nothing_for_either(sample: dict[str, Any]) -> None:
    first = rows(sample["result"])[0]

    def change(found: list[dict[str, Any]]) -> None:
        twin = copy.deepcopy(found[0])
        twin.update(id=f"r{len(found) + 1:03d}")
        found.append(twin)

    keys = set(admitted(_tampered(sample, change), sample["raw"]))
    assert (CLIENT, field(first, "donor_domain")) not in keys, keys
    assert len(keys) == 11, keys
