# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 13.2 (S2, root recheck 2): the inputs a reading is
computed from and the inputs hashed into its context have the same link-resolution semantics. Two raw bases that
exact_key aliases (`/a/%2e%2e` and `/`) hash to the same context, but the actual DOM extraction resolves a relative
link against them differently (`/a/child` against one, `/child` against the other). The producer must parse with
exactly what it hashes, or bind the actual effective representation; a reading must never be accepted for inputs it
was not computed from. Written before the fix.

Per the contract and root's receipt this is a seam defect (a reused, injected or cached REAL producer result); it is
not a demonstrated failure of the default Fetcher path, which canonicalizes its final URL.

The tests do not choose between the two admissible fixes. The invariant they pin, through producer -> session ->
admission, is: whenever two inputs have the same context hash they were parsed the same way, and a cached real
reading is accepted for a fetch only when it is what the actual extractor yields for that fetch's own inputs (a
mismatch is also acceptable). Real isolated DOM parses; fake clock and transport; no network; bounded waits.

Assumptions beyond the contract's names (listed in the falsifier's report): reading["context_sha256"] and
reading["nodes"][i]["link_key"] / ["preorder"]; the row outcome for a refused reading is
`unavailable:reading_mismatch`.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tests import donor_read_session_fakes as fakes
from tests.donor_read_session_fakes import Book, FakeClock, Page, call_with_timeout, donor, field, html, rows
from tests.donor_read_session_fakes import new_session, offer, start_and_bind

C0 = 1000.0
S = "client.example"
SOURCE = "https://alias-source.example/post"
BODY = html('<div class="comment"><a href="child">them</a></div>')
MISMATCH = "unavailable:reading_mismatch"
ROOT, A = "https://client.example/", "https://client.example/a/"

# (id, base a, base b): exact_key aliases the two, yet a relative link resolves to a different URL against them
DIVERGENT = [
    ("encoded-dotdot", "https://client.example/a/%2e%2e", ROOT),
    ("encoded-dotdot-upper", "https://client.example/a/%2E%2E", ROOT),
    ("plain-dotdot", "https://client.example/a/..", ROOT),
    ("deep-dotdots", "https://client.example/a/b/%2e%2e/%2e%2e", ROOT),
]
# genuine URI equivalences: the same link resolves to the same URL against both
EQUIVALENT = [
    ("dot-segment", "https://client.example/a/./", A),
    ("default-port-and-case", "https://CLIENT.example:443/a/", A),
    ("encoded-dot", "https://client.example/a/%2e/", A),
    ("dotdot-inside-the-path", "https://client.example/a/%2e%2e/b", "https://client.example/b"),
]


def real(final_url: str | None, *, url_from: str = SOURCE, targets: tuple[str, ...] = (),
         transport_encoding: str | None = None) -> Any:
    return fakes.dom().read_whole_document(BODY, url_from, list(targets), subject=S, final_url=final_url,
                                           transport_encoding=transport_encoding, left=lambda: 60.0)


def links(reading: Any) -> list[tuple[Any, Any]]:
    return [(n["preorder"], n["link_key"]) for n in field(reading, "nodes")]


def run_with(reader: Any, final_url: str | None, *, charset: str | None = None, url_from: str = SOURCE) -> tuple[Any, Any]:
    """One donor, fetched with these inputs, read by `reader`; returns (row, admitted mapping)."""
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    book = Book(FakeClock(C0), threads=1)
    if reader is not None:
        book.reader = reader  # type: ignore[method-assign]
    row = donor("alias-source.example", url=url_from)
    book.pages[url_from] = Page(answer={"outcome": "fetched", "body": BODY, "final_url": final_url,
                                        "charset": charset})
    run = new_session(book, [S], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, [row])
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    raw = {"client": {"domain": S, "donors": [row]}, "competitors": []}
    return rows(result)[0], admitted_page_evidence(result, raw)[0]


def cached(reading: Any) -> Any:
    """A reader that hands back one earlier REAL reading (a copy), whatever the call's inputs are."""
    def reader(*_args: Any, **_kwargs: Any) -> Any:
        return copy.deepcopy(reading)

    return reader


# ======================================================================================================================
# The producer: one context hash, one way of parsing
# ======================================================================================================================


@pytest.mark.parametrize("case", DIVERGENT, ids=[c[0] for c in DIVERGENT])
def test_two_bases_with_one_context_hash_are_parsed_the_same_way(case: tuple[str, str, str]) -> None:
    _name, base_a, base_b = case
    a, b = real(base_a), real(base_b)
    assert field(a, "capture_sha256") == field(b, "capture_sha256")
    if field(a, "context_sha256") == field(b, "context_sha256"):
        assert links(a) == links(b), (links(a), links(b))


@pytest.mark.parametrize("pair", [("https://client.example/a/%2e%2e", ROOT), ("https://client.example/a/..", ROOT)],
                         ids=["encoded-dotdot", "plain-dotdot"])
def test_two_requested_urls_with_one_context_hash_are_parsed_the_same_way(pair: tuple[str, str]) -> None:
    """With no final URL the requested url_from is the base of the relative link."""
    a, b = real(None, url_from=pair[0]), real(None, url_from=pair[1])
    if field(a, "context_sha256") == field(b, "context_sha256"):
        assert links(a) == links(b), (links(a), links(b))


@pytest.mark.parametrize("case", EQUIVALENT, ids=[c[0] for c in EQUIVALENT])
def test_genuinely_equivalent_bases_are_parsed_the_same_way(case: tuple[str, str, str]) -> None:
    """Control: a real URI equivalence changes nothing the extractor sees."""
    _name, base_a, base_b = case
    assert links(real(base_a)) == links(real(base_b))


@pytest.mark.parametrize("target", ["https://client.example/a/%2e%2e/x", "https://CLIENT.example:443/x",
                                    "https://client.example/x#frag"])
def test_aliased_targets_are_parsed_the_same_way(target: str) -> None:
    """Control: a target that exact_key merges with another is found the same way."""
    assert links(real(ROOT, targets=(target,))) == links(real(ROOT, targets=("https://client.example/x",)))
    assert field(real(ROOT, targets=(target,)), "context_sha256") == \
        field(real(ROOT, targets=("https://client.example/x",)), "context_sha256")


# ======================================================================================================================
# Through the session and final admission
# ======================================================================================================================


def _accepted_only_when_true(row: Any, mapping: Any, truth: Any) -> None:
    """The reading was accepted only if it is what the actual extractor yields for this fetch's own inputs."""
    if field(row, "outcome") == MISMATCH:
        assert field(row, "nodes", []) == [] and mapping == {}
        return
    assert [(n["preorder"], n["link_key"]) for n in field(row, "nodes")] == links(truth), \
        (field(row, "outcome"), [n["link_key"] for n in field(row, "nodes")], [k for _p, k in links(truth)])


@pytest.mark.parametrize("case", DIVERGENT, ids=[c[0] for c in DIVERGENT])
@pytest.mark.parametrize("reverse", [False, True], ids=["cached-from-a", "cached-from-b"])
def test_a_cached_real_reading_of_an_aliased_base_is_not_taken_for_the_actual_one(
        case: tuple[str, str, str], reverse: bool) -> None:
    """Root's recipe: the reading was computed against one raw base and is replayed for a fetch whose effective base
    is its alias; the extractor would have found a different link."""
    _name, base_a, base_b = case
    old, actual = (base_b, base_a) if reverse else (base_a, base_b)
    row, mapping = run_with(cached(real(old)), actual)
    _accepted_only_when_true(row, mapping, real(actual))


@pytest.mark.parametrize("case", DIVERGENT, ids=[c[0] for c in DIVERGENT])
def test_the_default_reader_keeps_the_links_of_its_own_fetch(case: tuple[str, str, str]) -> None:
    """Control: the shared fake's reader parses each call's own inputs, so each fetch yields what the extractor
    yields for it, and a read row is admitted."""
    _name, base_a, _b = case
    row, mapping = run_with(None, base_a)
    assert field(row, "outcome") == "read_whole" and len(mapping) == 1
    _accepted_only_when_true(row, mapping, real(base_a))


@pytest.mark.parametrize("case", EQUIVALENT, ids=[c[0] for c in EQUIVALENT])
def test_a_cached_reading_of_a_genuinely_equivalent_base_is_accepted_only_when_true(
        case: tuple[str, str, str]) -> None:
    """Control: replaying an equivalent base is fine (accepted with the true links) or refused, never wrong."""
    _name, base_a, base_b = case
    row, mapping = run_with(cached(real(base_a)), base_b)
    _accepted_only_when_true(row, mapping, real(base_b))


@pytest.mark.parametrize("case", EQUIVALENT, ids=[c[0] for c in EQUIVALENT])
def test_the_honest_reading_of_an_equivalent_base_is_read_and_admitted(case: tuple[str, str, str]) -> None:
    """Control: genuine equivalences are never refused when the reading is the fetch's own."""
    _name, _a, base_b = case
    row, mapping = run_with(None, base_b)
    assert field(row, "outcome") == "read_whole" and len(mapping) == 1


def test_a_reading_computed_for_another_transport_charset_is_refused() -> None:
    """Control (charset variant): the label is part of the context, so a reading for 'utf-8' is not the reading of a
    fetch that carried no charset."""
    row, mapping = run_with(cached(real(ROOT, transport_encoding="utf-8")), ROOT, charset=None)
    assert field(row, "outcome") == MISMATCH and field(row, "nodes", []) == [] and mapping == {}


def test_a_cached_reading_of_another_requested_url_with_the_same_key_is_not_taken_for_this_one() -> None:
    """Requested-URL variant at the session: no final URL is known, so the requested URL is the base. The reading
    was computed for `/a/%2e%2e`, the fetch is for `/`."""
    old_url, url = "https://client.example/a/%2e%2e", ROOT
    row, mapping = run_with(cached(real(None, url_from=old_url)), None, url_from=url)
    _accepted_only_when_true(row, mapping, real(None, url_from=url))
