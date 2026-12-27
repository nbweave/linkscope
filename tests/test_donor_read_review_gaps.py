"""Integrator tests for the five gaps the narrow follow-up review found (contract section 11; written by the
integrator after the review, not by the independent falsifier): a mid-body cut is journaled once, a chunked body cut
before its last chunk is truncated_body, only the exact Ahrefs adapter class is a live source, a parse refused by a
closed owner is cancelled (not a parser error), and a reading without a string outcome is not bound."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from linkscope.pagereads import dom_reading
from linkscope.pagereads.fetch import DeadlineReached
from linkscope.pipeline import _admission
from linkscope.pipeline import donor_reads
from linkscope.pipeline.runner import _admission_calls
from linkscope.sources.ahrefs import AhrefsSource
from tests.donor_read_fakes import RecordingTransport, live_source
from tests.test_pagereads_body_framing import (HTML, PAGE_URL, ROBOTS_OPEN, answer, chunked, fetcher,
                                                    response, serve)


# ---- 1: a request a stop cut mid-body gets one end record --------------------------------------------------------


def test_a_mid_body_cut_is_journaled_once_as_deadline_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = HTML * 20
    head = answer(b"", {"Content-Length": str(len(payload)), "Content-Type": "text/html"})
    made = serve(monkeypatch, ROBOTS_OPEN, answer(payload, {"Content-Length": str(len(payload)),
                                                            "Content-Type": "text/html"}))

    def stop() -> bool:  # true once the page's socket has served any body byte
        page = [s for s in made if s.sent.startswith(b"GET /post ")]
        return bool(page) and page[0].served[0] > len(head)

    f = fetcher(should_stop=stop)
    with pytest.raises(DeadlineReached):
        f.fetch_page(PAGE_URL)
    cut = [r for r in f.requests if r.get("kind") == "page"]
    assert len(cut) == 1, cut
    assert (cut[0]["outcome"], cut[0]["cut_phase"]) == ("deadline_cut", "body") and cut[0]["n"] is not None


# ---- 2: a chunked body without its terminating chunk -------------------------------------------------------------


def test_a_chunked_body_cut_before_its_last_chunk_is_truncated_body() -> None:
    raw = answer(chunked(HTML, terminated=False), {"Transfer-Encoding": "chunked"})
    body, outcome, _received, _expanded = fetcher()._read_body(response(raw), 1_000_000, False)
    assert (body, outcome) == (b"", "truncated_body")


# ---- 3: only the exact adapter class is a live source ------------------------------------------------------------


class _Subclass(AhrefsSource):
    pass


@pytest.mark.parametrize("make", [
    lambda: _Subclass.__new__(_Subclass),
    lambda: mock.MagicMock(spec=AhrefsSource),
], ids=["subclass", "mock_with_spec"])
def test_a_subclass_or_a_mock_of_the_adapter_is_refused(make: Any) -> None:
    refusal = _admission._donor_reads_source_refusal(SimpleNamespace(source=make()), _admission_calls())
    assert refusal is not None and "not the live adapter" in refusal


def test_the_adapter_itself_is_admitted() -> None:
    source = live_source(RecordingTransport())
    assert _admission._donor_reads_source_refusal(SimpleNamespace(source=source), _admission_calls()) is None


# ---- 4: a parse a closed owner refused ---------------------------------------------------------------------------


def test_a_parse_refused_by_a_closed_owner_is_cancelled_not_a_parser_error() -> None:
    owner = dom_reading.ParserOwner()
    owner.close()
    page = b'<html><body><p>see <a href="https://client.example/x">client</a></p></body></html>'
    reading = dom_reading.read_whole_document(page, "https://donor.example/post", [], subject="client.example",
                                              final_url=None, transport_encoding="utf-8", left=lambda: 30.0,
                                              parsers=owner)
    assert reading["outcome"] == "unavailable:cancelled" and reading["nodes"] == []


# ---- 5: a reading must name its outcome --------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", [None, 7])
def test_a_reading_without_a_string_outcome_is_not_bound(outcome: Any) -> None:
    body = b"<html></html>"
    facts = {"outcome": outcome, "capture_sha256": hashlib.sha256(body).hexdigest(), "dom_complete": None,
             "nodes": []}
    assert donor_reads._bound_reading(facts, body, "client.example") is False
    assert donor_reads._bound_reading({**facts, "outcome": "read_no_subject_link"}, body, "client.example") is True
