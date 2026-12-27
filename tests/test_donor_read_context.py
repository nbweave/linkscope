# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 12.3 (Q3, root seq 394): a reading carries the context it
was computed from, the session refuses a reading whose context is not the row's actual fetch context, and final
admission recomputes the context hash from the row's own candidate, final key, subject, charset and targets. Written
before the fix.

Root's recipe: identical HTML with href="/services"; the first donor's final URL is https://client.example/post (the
relative link is a subject link), the second's is https://context-b.example/p (it is not). An independently cached
first REAL reading passes the capture and subject checks and both donors become crowd; the real second parse is
read_no_subject_link. The stale cache is written in this file (StaleCache), not taken from the shared fake.

Fake clock and fake transport (tests/donor_read_session_fakes.py); the DOM reading runs in its real isolated
child (no network). Every wait is bounded.

Assumptions beyond the contract's names (listed in the falsifier's report):
- a reading is a mapping with `context` = {"url_from", "final_url", "subject", "transport_encoding", "targets"}
  (url_from and final_url as exact keys, the effective final URL being url_from when none is given; targets the
  sorted exact keys) and `context_sha256` (64 hex); the hash formula itself is not pinned: admission tests take a
  genuine row's hash and change the inputs around it;
- the row keeps `context_sha256` next to `capture_sha256`;
- a refused reading is the row outcome `unavailable:reading_mismatch` with no nodes (the contract's own label);
- admission refuses a row whose context_sha256 does not match (it admits no category for that row).
"""

from __future__ import annotations

import copy
import dataclasses
import re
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
    field,
    html,
    new_session,
    offer,
    rows,
    start_and_bind,
)

C0 = 1000.0
CLIENT = "client.example"
BODY = html(comment("/services"))  # relative: the base (the final URL) decides whose link it is
SERVICES = "https://client.example/services"
FIRST_FINAL, SECOND_FINAL = "https://client.example/post", "https://context-b.example/p"
MISMATCH = "unavailable:reading_mismatch"
SHA256 = re.compile(r"[0-9a-f]{64}")


def _real(body: bytes, url_from: str, targets: list[str], *, subject: str = CLIENT, final_url: str | None = None,
          transport_encoding: str | None = None) -> Any:
    return fakes.dom().read_whole_document(body, url_from, targets, subject=subject, final_url=final_url,
                                           transport_encoding=transport_encoding, left=lambda: 30.0)


def _fetched(final_url: str, body: bytes = BODY, charset: str | None = None) -> Page:
    return Page(answer={"outcome": "fetched", "final_url": final_url, "charset": charset, "body": body})


def admitted(result: Any, raw: dict[str, Any]) -> dict[Any, Any]:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    return admitted_page_evidence(result, raw)[0]


def raw_of(donors: list[dict[str, Any]]) -> dict[str, Any]:
    return {"client": {"domain": CLIENT, "donors": donors}, "competitors": []}


def run_session(book: Book, donors: list[dict[str, Any]]) -> Any:
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        return call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)


class StaleCache:
    """An independent reader with a stale cache: the real reading of the first body it sees, handed (a copy) to every
    later call that has the same bytes, whatever else differs."""

    def __init__(self) -> None:
        self.cache: dict[bytes, Any] = {}
        self.calls: list[str] = []

    def __call__(self, body: bytes, url_from: str, targets: Any, **kwargs: Any) -> Any:
        self.calls.append(url_from)
        if body not in self.cache:
            self.cache[body] = fakes.dom().read_whole_document(body, url_from, targets, **kwargs)
        return copy.deepcopy(self.cache[body])


# ======================================================================================================================
# The reading carries its context
# ======================================================================================================================


def test_a_reading_carries_the_context_it_was_computed_from() -> None:
    from linkscope.pagereads.evidence import exact_key

    reading = _real(BODY, "https://donor.example/p", [SERVICES], final_url=FIRST_FINAL, transport_encoding="utf-8")
    assert SHA256.fullmatch(str(field(reading, "context_sha256", ""))), field(reading, "context_sha256", None)
    context = field(reading, "context", None)
    assert context == {"url_from": exact_key("https://donor.example/p"), "final_url": exact_key(FIRST_FINAL),
                       "subject": CLIENT, "transport_encoding": "utf-8", "targets": [exact_key(SERVICES)]}, context


def test_the_same_bytes_read_in_another_context_have_another_context_hash() -> None:
    first = _real(BODY, "https://donor.example/p", [], final_url=FIRST_FINAL)
    second = _real(BODY, "https://donor.example/p", [], final_url=SECOND_FINAL)
    again = _real(BODY, "https://donor.example/p", [], final_url=FIRST_FINAL)
    assert field(first, "capture_sha256") == field(second, "capture_sha256")
    assert SHA256.fullmatch(str(field(first, "context_sha256", "")))
    assert field(first, "context_sha256") != field(second, "context_sha256"), "context not part of the hash"
    assert field(first, "context_sha256") == field(again, "context_sha256")


# ======================================================================================================================
# The session refuses a reading that was not computed from this row's fetch inputs
# ======================================================================================================================


def _recipe(book: Book) -> tuple[list[dict[str, Any]], list[Any]]:
    """Two donors of one subject with the same bytes; the one the planner picks first fetches as the client's page
    (the relative link is a subject link), the other as context-b's (it is not). Returns (donors in pick order)."""
    donors = [donor("ctx-one.example", "/p"), donor("ctx-two.example", "/p")]
    order = fakes.ref_order(CLIENT, donors)
    finals = {order[0]: FIRST_FINAL, order[1]: SECOND_FINAL}
    for index, row in enumerate(donors):
        book.pages[row["url_from"]] = _fetched(finals[index])
    return donors, [donors[i] for i in order]


def test_a_stale_reading_from_another_context_is_never_admitted_as_this_rows_reading() -> None:
    cache = StaleCache()
    book = Book(FakeClock(C0), threads=1)
    book.reader = cache  # type: ignore[method-assign]  # the session's `reader` (5.1)
    donors, ordered = _recipe(book)
    result = run_session(book, donors)
    found = {field(r, "donor_domain"): r for r in rows(result)}
    first, second = (found[d["root_name_source"]] for d in ordered)
    assert cache.calls == [d["url_from"] for d in ordered]
    assert field(first, "outcome") == "read_whole" and field(first, "dom_complete") is True  # its own, real reading
    assert field(second, "outcome") == MISMATCH, (field(second, "outcome"), field(second, "nodes"))
    assert field(second, "nodes", []) == []
    assert set(admitted(result, raw_of(donors))) == {(CLIENT, ordered[0]["root_name_source"])}


def test_the_real_second_parse_is_the_honest_no_subject_link_reading() -> None:
    """Control for the test above, with the shared fake's reader (a real reading per complete input): the first
    donor is crowd, the second is read_no_subject_link, never a copy of the first."""
    book = Book(FakeClock(C0), threads=1)
    donors, ordered = _recipe(book)
    result = run_session(book, donors)
    found = {field(r, "donor_domain"): r for r in rows(result)}
    first, second = (found[d["root_name_source"]] for d in ordered)
    assert field(first, "outcome") == "read_whole"
    assert field(second, "outcome") == "read_no_subject_link", field(second, "outcome")
    assert field(second, "nodes", []) == []
    assert set(admitted(result, raw_of(donors))) == {(CLIENT, ordered[0]["root_name_source"])}


ACTUAL_FINAL = "https://client.example/deep/post"  # /services resolves to the subject's page here and below
LIES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "final_url": lambda kw: {**kw, "final_url": "https://client.example/other/page"},
    "url_from": lambda kw: {**kw, "url_from": "https://another-donor.example/post"},
    "transport_encoding": lambda kw: {**kw, "transport_encoding": "utf-8"},  # the page carries no charset
    "targets": lambda kw: {**kw, "targets": ["https://client.example/not-the-target"]},
}


@pytest.mark.parametrize("lie", sorted(LIES))
def test_a_genuine_reading_of_other_inputs_is_refused_whatever_the_input_that_differs(lie: str) -> None:
    """The reader parses the very bytes honestly but with one input changed: its capture, node ids and subject links
    are all valid for the row; only the context differs from the fetch."""
    def reader(body: bytes, url_from: str, targets: Any, *, subject: str, final_url: Any, transport_encoding: Any,
               left: Callable[[], float], **_rest: Any) -> Any:
        inputs = LIES[lie](dict(url_from=url_from, targets=list(targets), final_url=final_url,
                                transport_encoding=transport_encoding))
        return fakes.dom().read_whole_document(body, inputs["url_from"], inputs["targets"], subject=subject,
                                               final_url=inputs["final_url"],
                                               transport_encoding=inputs["transport_encoding"], left=left)

    book = Book(FakeClock(C0), threads=1)
    book.reader = reader  # type: ignore[method-assign]
    row = donor("lie.example", "/post", url_to=SERVICES)
    book.pages[row["url_from"]] = _fetched(ACTUAL_FINAL)
    result = run_session(book, [row])
    only = rows(result)[0]
    assert field(only, "outcome") == MISMATCH, (lie, field(only, "outcome"))
    assert field(only, "nodes", []) == []
    assert admitted(result, raw_of([row])) == {}


def test_a_reading_with_another_context_hash_is_refused() -> None:
    def reader(*args: Any, **kwargs: Any) -> Any:
        reading = copy.deepcopy(fakes.dom().read_whole_document(*args, **{**kwargs, "parsers": None}))
        reading["context_sha256"] = "0" * 64
        return reading

    book = Book(FakeClock(C0), threads=1)
    book.reader = reader  # type: ignore[method-assign]
    row = donor("hash.example", "/post")
    book.pages[row["url_from"]] = _fetched(ACTUAL_FINAL)
    result = run_session(book, [row])
    assert field(rows(result)[0], "outcome") == MISMATCH, field(rows(result)[0], "outcome")
    assert field(rows(result)[0], "nodes", []) == []


def test_an_honest_reading_is_accepted() -> None:
    """Control: nothing differs, so nothing is refused (a reader that is the real one, called as the session calls)."""
    def reader(*args: Any, **kwargs: Any) -> Any:
        return fakes.dom().read_whole_document(*args, **{**kwargs, "parsers": None})

    book = Book(FakeClock(C0), threads=1)
    book.reader = reader  # type: ignore[method-assign]
    row = donor("honest.example", "/post")
    book.pages[row["url_from"]] = _fetched(ACTUAL_FINAL)
    result = run_session(book, [row])
    assert field(rows(result)[0], "outcome") == "read_whole", field(rows(result)[0], "outcome")
    assert len(admitted(result, raw_of([row]))) == 1


def test_the_row_keeps_its_readings_context_hash() -> None:
    seen: list[Any] = []

    def reader(*args: Any, **kwargs: Any) -> Any:
        reading = fakes.dom().read_whole_document(*args, **{**kwargs, "parsers": None})
        seen.append(reading)
        return reading

    book = Book(FakeClock(C0), threads=1)
    book.reader = reader  # type: ignore[method-assign]
    row = donor("keeps.example", "/post")
    book.pages[row["url_from"]] = _fetched(ACTUAL_FINAL)
    result = run_session(book, [row])
    only = rows(result)[0]
    assert SHA256.fullmatch(str(field(only, "context_sha256", ""))), "the row does not keep its context_sha256"
    assert field(only, "context_sha256") == field(seen[0], "context_sha256", None)


# ======================================================================================================================
# Final admission recomputes the context hash from the row's own inputs
# ======================================================================================================================


@pytest.fixture(scope="module")
def genuine() -> dict[str, Any]:
    book = Book(FakeClock(C0), threads=1)
    row = donor("admit.example", "/post", url_to=SERVICES)
    book.pages[row["url_from"]] = _fetched(ACTUAL_FINAL, charset="utf-8")
    result = run_session(book, [row])
    only = rows(result)[0]
    assert field(only, "outcome") == "read_whole", field(only, "outcome")
    return {"result": result, "donor": row, "raw": raw_of([row])}


def _with_row(genuine: dict[str, Any], change: Callable[[dict[str, Any]], None]) -> Any:
    found = copy.deepcopy([dict(r) for r in rows(genuine["result"])])
    change(found[0])
    return dataclasses.replace(genuine["result"], rows=found)


def test_the_genuine_row_is_admitted(genuine: dict[str, Any]) -> None:
    """Control for the tampered rows below."""
    assert len(admitted(genuine["result"], genuine["raw"])) == 1


ROW_CHANGES: dict[str, Callable[[dict[str, Any]], None]] = {
    "context_sha256": lambda r: r.update(context_sha256="0" * 64),
    "context_sha256_removed": lambda r: r.pop("context_sha256", None),
    "final_key": lambda r: r.update(final_key="https://client.example/another/page"),
    "charset": lambda r: r.update(charset="windows-1251"),
}


@pytest.mark.parametrize("change", sorted(ROW_CHANGES))
def test_a_row_whose_context_does_not_match_its_hash_admits_nothing(genuine: dict[str, Any], change: str) -> None:
    result = _with_row(genuine, ROW_CHANGES[change])
    assert admitted(result, genuine["raw"]) == {}, f"{change}: the row was admitted"


def test_a_row_whose_candidate_targets_differ_from_the_hashed_ones_admits_nothing(genuine: dict[str, Any]) -> None:
    """The snapshot and raw.json agree with each other (so no sample check objects); the row's hash was computed for
    another url_to, so recomputing it from the candidate's targets disagrees."""
    other = {**genuine["donor"], "url_to": "https://client.example/something-else"}
    snapshots = [(domain, tuple(fakes.snapshot([other]))) for domain, _texts in genuine["result"].snapshots]
    result = dataclasses.replace(genuine["result"], snapshots=snapshots)
    assert admitted(result, raw_of([other])) == {}
