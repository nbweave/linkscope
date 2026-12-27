# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 12.2 (Q2, root seq 394): the end of a gzip or deflate
stream is not the end of the HTTP body. The body is read to its transport end (Content-Length met, chunked
terminator, or EOF for an unknown length); a byte after the coded stream (a second gzip member, trailing data) is
refused as `unsupported_coding`, a transport that ends early is `truncated_body`, and a first decoded member is never
returned as the whole body. One complete coded stream exactly filling the transport, and an identity body of unknown
length ending at EOF, stay usable. Written before the fix.

No socket: the in-memory fake socket and helpers of test_pagereads_body_framing.py (real http.client responses over
fake bytes; the fetch path replaces socket.create_connection with the same fake).

Assumptions beyond the contract's names (listed in the falsifier's report):
- Fetcher._read_body keeps its signature and result shape ((body, outcome, received, expanded)); a refused body is
  (b"", "unsupported_coding" | "truncated_body", ...); fetch_page returns that outcome string and no "body";
- trailing bytes of ANY value after the end of the coded stream are refused (zero padding included);
- a chunked body whose terminating chunk is missing after a complete coded stream may raise http.client's
  IncompleteRead (an ordinary transport error) or return truncated_body: never a usable body.
"""

from __future__ import annotations

import http.client
import random
import zlib
from typing import Any

import pytest

from tests.test_pagereads_body_framing import (
    HTML,
    PAGE_URL,
    ROBOTS_OPEN,
    answer,
    chunked,
    deflate,
    fetcher,
    gz,
    response,
    serve,
)

SECOND = b"<!-- a second member that the first one must never stand in for -->"
BOUNDED = [False, True]


def _read(raw: bytes, *, bounded: bool = False) -> tuple[bytes, str]:
    body, outcome, _received, _expanded = fetcher()._read_body(response(raw), 2_000_000, False, bounded=bounded)
    return body, outcome


def _members() -> bytes:
    return gz(HTML) + gz(SECOND)


# ---- bytes after the coded stream: unsupported_coding --------------------------------------------------------------


@pytest.mark.parametrize("bounded", BOUNDED)
@pytest.mark.parametrize("framing", ["length", "eof"])
def test_a_second_gzip_member_is_unsupported_coding_never_the_first_member(framing: str, bounded: bool) -> None:
    wire = _members()
    headers = {"Content-Encoding": "gzip", "Content-Type": "text/html"}
    if framing == "length":
        headers["Content-Length"] = str(len(wire))
    assert _read(answer(wire, headers), bounded=bounded) == (b"", "unsupported_coding")


@pytest.mark.parametrize("trailer", [b"junk after the stream", b"\x00\x00\x00\x00"], ids=["text", "zero-padding"])
@pytest.mark.parametrize("code", ["gzip", "deflate"])
@pytest.mark.parametrize("framing", ["length", "eof"])
def test_trailing_bytes_after_a_coded_stream_are_unsupported_coding(code: str, framing: str, trailer: bytes) -> None:
    wire = (gz(HTML) if code == "gzip" else deflate(HTML)) + trailer
    headers = {"Content-Encoding": code}
    if framing == "length":
        headers["Content-Length"] = str(len(wire))
    assert _read(answer(wire, headers)) == (b"", "unsupported_coding")


@pytest.mark.parametrize("code", ["gzip", "deflate"])
def test_a_chunked_coded_body_with_bytes_after_the_stream_is_unsupported_coding(code: str) -> None:
    wire = (_members() if code == "gzip" else deflate(HTML) + b"tail")
    raw = answer(chunked(wire, 40), {"Content-Encoding": code, "Transfer-Encoding": "chunked"})
    assert _read(raw) == (b"", "unsupported_coding")


def test_one_extra_byte_after_a_gzip_stream_is_unsupported_coding() -> None:
    wire = gz(HTML) + b"\x1f"
    assert _read(answer(wire, {"Content-Encoding": "gzip", "Content-Length": str(len(wire))})) \
        == (b"", "unsupported_coding")


def test_fetch_page_refuses_a_page_with_a_second_gzip_member(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = _members()
    serve(monkeypatch, ROBOTS_OPEN, answer(wire, {"Content-Encoding": "gzip", "Content-Length": str(len(wire)),
                                                  "Content-Type": "text/html; charset=utf-8"}))
    result = fetcher().fetch_page(PAGE_URL)
    assert result["outcome"] == "unsupported_coding" and "body" not in result, \
        {k: v for k, v in result.items() if k != "body"}


# ---- a transport that ends early: truncated_body -------------------------------------------------------------------


@pytest.mark.parametrize("bounded", BOUNDED)
@pytest.mark.parametrize("code", ["gzip", "deflate"])
def test_a_coded_stream_that_ends_while_content_length_has_bytes_left_is_truncated_body(
        code: str, bounded: bool) -> None:
    whole = gz(HTML) if code == "gzip" else deflate(HTML)
    raw = answer(whole, {"Content-Encoding": code, "Content-Length": str(len(whole) + 50)})  # 50 bytes never come
    assert _read(raw, bounded=bounded) == (b"", "truncated_body")


def test_a_chunked_coded_stream_without_its_terminating_chunk_is_no_usable_body() -> None:
    raw = answer(chunked(gz(HTML), 40, terminated=False), {"Content-Encoding": "gzip",
                                                           "Transfer-Encoding": "chunked"})
    try:
        body, outcome = _read(raw)
    except http.client.HTTPException:  # IncompleteRead: an ordinary transport error, no body either
        return
    assert (body, outcome) == (b"", "truncated_body")


def test_fetch_page_reports_a_coded_page_cut_before_its_content_length_as_truncated_body(
        monkeypatch: pytest.MonkeyPatch) -> None:
    whole = gz(HTML)
    serve(monkeypatch, ROBOTS_OPEN, answer(whole, {"Content-Encoding": "gzip",
                                                   "Content-Length": str(len(whole) + 50),
                                                   "Content-Type": "text/html; charset=utf-8"}))
    result = fetcher().fetch_page(PAGE_URL)
    assert result["outcome"] == "truncated_body" and "body" not in result, \
        {k: v for k, v in result.items() if k != "body"}


# ---- positive controls: nothing usable is refused -------------------------------------------------------------------


@pytest.mark.parametrize("bounded", BOUNDED)
@pytest.mark.parametrize("code", ["gzip", "deflate"])
@pytest.mark.parametrize("framing", ["length", "eof"])
def test_one_complete_coded_stream_filling_the_transport_is_ok(code: str, framing: str, bounded: bool) -> None:
    whole = gz(HTML) if code == "gzip" else deflate(HTML)
    headers = {"Content-Encoding": code}
    if framing == "length":
        headers["Content-Length"] = str(len(whole))
    assert _read(answer(whole, headers), bounded=bounded) == (HTML, "ok")


@pytest.mark.parametrize("code", ["gzip", "deflate"])
def test_one_complete_chunked_coded_stream_is_ok(code: str) -> None:
    whole = gz(HTML) if code == "gzip" else deflate(HTML)
    raw = answer(chunked(whole, 40), {"Content-Encoding": code, "Transfer-Encoding": "chunked"})
    assert _read(raw) == (HTML, "ok")


def test_a_large_coded_stream_over_many_reads_is_ok() -> None:
    big = random.Random(7).randbytes(20_000)  # incompressible: the coded stream spans many 32-byte reads
    coded = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    wire = coded.compress(big) + coded.flush()
    assert len(wire) > 5_000
    assert _read(answer(wire, {"Content-Encoding": "gzip", "Content-Length": str(len(wire))})) == (big, "ok")


def test_an_unknown_length_identity_body_ending_at_eof_stays_ok() -> None:
    assert _read(answer(HTML, {"Content-Type": "text/html"})) == (HTML, "ok")


def test_fetch_page_with_one_complete_gzip_member_is_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    whole = gz(HTML)
    serve(monkeypatch, ROBOTS_OPEN, answer(whole, {"Content-Encoding": "gzip", "Content-Length": str(len(whole)),
                                                   "Content-Type": "text/html; charset=utf-8"}))
    result: Any = fetcher().fetch_page(PAGE_URL)
    assert (result["outcome"], result.get("body")) == ("fetched", HTML)
