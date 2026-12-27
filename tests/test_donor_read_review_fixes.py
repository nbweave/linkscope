"""Two defensive fixes a review found: raw donors are compared to the snapshot rows after a JSON round trip, and a
row whose committed outcome is not a read never keeps nodes."""

from __future__ import annotations

import copy
from typing import Any

from linkscope.pagereads import dom_reading
from linkscope.pipeline.donor_reads_record import admitted_page_evidence
from tests.donor_read_session_fakes import (Book, FakeClock, Page, comment, eligible_donors, field, html, rows)
from tests.test_donor_read_bindings import CLIENT, run_session, raw_of

C0 = 1000.0


def _one_donor_run(book: Book, **extra: Any) -> tuple[Any, list[dict[str, Any]]]:
    donors = eligible_donors("fix", 1)
    donors[0].update(extra)
    book.pages[donors[0]["url_from"]] = Page(body=html(comment("https://client.example/services")))
    result, _run = run_session([(CLIENT, donors)], book)
    return result, donors


def test_a_raw_donor_holding_a_tuple_still_matches_its_json_snapshot() -> None:
    result, donors = _one_donor_run(Book(FakeClock(C0), threads=1), tags=("a", "b"))
    assert isinstance(donors[0]["tags"], tuple)
    mapping, _dropped = admitted_page_evidence(result, raw_of([(CLIENT, donors)]))
    assert set(mapping) == {(CLIENT, donors[0]["root_name_source"])}


def test_a_genuinely_different_raw_donor_is_still_refused() -> None:
    result, donors = _one_donor_run(Book(FakeClock(C0), threads=1), tags=("a", "b"))
    other = copy.deepcopy(donors)
    other[0]["tags"] = ("a", "c")
    assert admitted_page_evidence(result, raw_of([(CLIENT, other)])) == ({}, 0)


def test_a_cut_label_returned_with_nodes_commits_no_nodes() -> None:
    book = Book(FakeClock(C0), threads=1)

    def reader(*args: Any, **kwargs: Any) -> Any:
        reading = copy.deepcopy(dom_reading.read_whole_document(*args, **kwargs))
        assert reading["nodes"], reading
        reading["outcome"] = "unavailable:donor_window"
        return reading

    book.reader = reader  # type: ignore[method-assign]
    result, donors = _one_donor_run(book)
    row = rows(result)[0]
    assert field(row, "outcome") == "unavailable:donor_window"
    assert field(row, "nodes", []) == []
    assert admitted_page_evidence(result, raw_of([(CLIENT, donors)])) == ({}, 0)
