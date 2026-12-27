# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004, section 11.2 (body completeness and stop, in
Fetcher._read_body only). Written from the contract before the fix.

No socket: every response is a real http.client.HTTPResponse over an in-memory fake socket whose makefile() hands
out the raw HTTP bytes a few at a time, so it runs under the offline guard. The fetch-path cases replace
socket.create_connection with the same fake (the resolver and address policy are injected), so the real
Fetcher._send, _read_robots and fetch_page run without any network.

Assumptions beyond the contract's names (listed in the falsifier's report):
- Fetcher._read_body keeps its signature (response, cap, truncate, bounded=False) -> (body, outcome, received,
  expanded); a truncated framing is the outcome string "truncated_body" with an empty body; fetch_page then
  returns {"outcome": "truncated_body", ...} without "body".
- A body read that should_stop() cuts raises linkscope.pagereads.fetch.DeadlineReached out of _read_body and out of
  fetch_page.
- A chunked body that ends before its terminating chunk may either raise http.client's IncompleteRead (an ordinary
  transport error, as today) or return "truncated_body"; either way no usable body.
- Physical body reads are response.read1 (and, counted too, read/readinto/peek).
"""

from __future__ import annotations

import gzip
import http.client
import io
import socket
import zlib
from collections.abc import Callable
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pagereads.fetch import DeadlineReached, Fetcher, FetchLimits

STEP = 32  # bytes per raw read: a body is many read1 calls
HTML = (b"<!DOCTYPE html><html><head><meta charset=utf-8><title>t</title></head><body>"
        + b"<p>line of text that repeats</p>\n" * 40 + b"</body></html>")


# ---- an in-memory socket -------------------------------------------------------------------------------------------


class _Trickle(io.RawIOBase):
    """Raw bytes handed out at most `step` at a time, then EOF."""

    def __init__(self, data: bytes, step: int, served: list[int]) -> None:
        self._data, self._step, self._pos, self._served = data, step, 0, served

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        n = min(len(buffer), self._step, len(self._data) - self._pos)
        buffer[:n] = self._data[self._pos:self._pos + n]
        self._pos += n
        self._served[0] += n
        return n


class FakeSocket:
    """What http.client needs from a socket: makefile() over the raw answer, sendall() recorded."""

    def __init__(self, answer: bytes | Callable[[bytes], bytes], step: int = STEP) -> None:
        self.answer, self.step = answer, step
        self.sent = bytearray()
        self.served = [0]

    def makefile(self, mode: str = "rb", *args: Any, **kwargs: Any) -> io.BufferedReader:
        data = self.answer(bytes(self.sent)) if callable(self.answer) else self.answer
        return io.BufferedReader(_Trickle(data, self.step, self.served), buffer_size=self.step)

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def settimeout(self, _value: Any) -> None:
        pass

    def setsockopt(self, *_args: Any) -> None:
        pass

    def close(self) -> None:
        pass


def answer(body: bytes, headers: dict[str, str] | None = None, status: str = "200 OK") -> bytes:
    lines = [f"HTTP/1.1 {status}"] + [f"{k}: {v}" for k, v in (headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def response(raw: bytes) -> http.client.HTTPResponse:
    resp = http.client.HTTPResponse(FakeSocket(raw), method="GET")  # type: ignore[arg-type]
    resp.begin()
    return resp


class Reads:
    """Counts every physical body read made on one response (read1, and read/readinto/peek should a fix use them)."""

    def __init__(self, resp: http.client.HTTPResponse, *, on_read: Callable[[int], None] | None = None) -> None:
        self.count = 0
        for name in ("read1", "read", "readinto", "peek"):
            real = getattr(resp, name)

            def counted(*args: Any, _real: Any = real, **kwargs: Any) -> Any:
                self.count += 1
                if on_read is not None:
                    on_read(self.count)
                return _real(*args, **kwargs)

            setattr(resp, name, counted)


def fetcher(**overrides: Any) -> Fetcher:
    limits = overrides.pop("limits", FetchLimits(max_requests=20, per_host_interval_s=0.0, total_s=10.0,
                                                 read_gap_s=5.0, connect_timeout_s=5.0, dns_timeout_s=5.0))
    return Fetcher(limits, resolver=lambda _host, _port: ["93.184.216.34"],
                   address_allowed=lambda _address: True, sleep=lambda _s: None, **overrides)


def gz(data: bytes) -> bytes:
    return gzip.compress(data)


def deflate(data: bytes) -> bytes:
    return zlib.compress(data)


def chunked(data: bytes, size: int = 50, *, terminated: bool = True) -> bytes:
    out = b"".join(b"%x\r\n%s\r\n" % (len(data[i:i + size]), data[i:i + size]) for i in range(0, len(data), size))
    return out + (b"0\r\n\r\n" if terminated else b"")


# ---- truncated framing: never a usable body ------------------------------------------------------------------------


@pytest.mark.parametrize("bounded", [False, True])
def test_content_length_200_with_100_bytes_then_eof_is_truncated_body(bounded: bool) -> None:
    resp = response(answer(HTML[:100], {"Content-Length": "200", "Content-Type": "text/html"}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False, bounded=bounded)
    assert (outcome, body) == ("truncated_body", b""), (outcome, len(body))


def test_chunked_without_its_terminating_chunk_is_no_usable_body() -> None:
    resp = response(answer(chunked(HTML, terminated=False), {"Transfer-Encoding": "chunked"}))
    try:
        body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    except http.client.HTTPException:  # IncompleteRead: an ordinary transport error, no body either
        return
    assert (outcome, body) == ("truncated_body", b""), (outcome, len(body))


@pytest.mark.parametrize("code", ["gzip", "deflate"])
@pytest.mark.parametrize("declared", [True, False], ids=["length-of-the-cut-stream", "eof-framed"])
def test_a_content_coded_stream_that_never_reached_its_end_is_truncated_body(code: str, declared: bool) -> None:
    whole = gz(HTML) if code == "gzip" else deflate(HTML)
    cut = whole[:len(whole) // 2]
    headers = {"Content-Encoding": code, "Content-Type": "text/html"}
    if declared:  # the HTTP framing is complete; the coded stream inside it is not
        headers["Content-Length"] = str(len(cut))
    resp = response(answer(cut, headers))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("truncated_body", b""), (outcome, len(body))


@pytest.mark.parametrize("bounded", [False, True])
def test_a_truncated_robots_txt_with_a_declared_length_is_not_complete(bounded: bool) -> None:
    rules = b"User-agent: *\nDisallow: /private\n" + b"Allow: /a\n" * 30
    resp = response(answer(rules[:60], {"Content-Length": str(len(rules)), "Content-Type": "text/plain"}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 512_000, True, bounded=bounded)
    assert (outcome, body) == ("truncated_body", b""), (outcome, body)


# ---- complete framing: positive controls ---------------------------------------------------------------------------


@pytest.mark.parametrize("bounded", [False, True])
def test_a_complete_content_length_body_is_ok_with_its_exact_bytes(bounded: bool) -> None:
    resp = response(answer(HTML, {"Content-Length": str(len(HTML)), "Content-Type": "text/html"}))
    body, outcome, received, _expanded = fetcher()._read_body(resp, 2_000_000, False, bounded=bounded)
    assert (outcome, body, received) == ("ok", HTML, len(HTML))


def test_a_complete_chunked_body_is_ok_with_its_exact_bytes() -> None:
    resp = response(answer(chunked(HTML), {"Transfer-Encoding": "chunked"}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("ok", HTML)


@pytest.mark.parametrize("code", ["gzip", "deflate"])
def test_a_complete_coded_body_is_ok_with_its_exact_bytes(code: str) -> None:
    whole = gz(HTML) if code == "gzip" else deflate(HTML)
    resp = response(answer(whole, {"Content-Encoding": code, "Content-Length": str(len(whole))}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("ok", HTML)


def test_a_complete_robots_txt_is_ok() -> None:
    rules = b"User-agent: *\nDisallow: /private\n"
    resp = response(answer(rules, {"Content-Length": str(len(rules))}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 512_000, True)
    assert (outcome, body) == ("ok", rules)


def test_an_unknown_length_identity_body_ending_at_eof_stays_usable() -> None:
    resp = response(answer(HTML, {"Content-Type": "text/html"}))  # no Content-Length, not chunked, identity
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("ok", HTML)


# ---- should_stop before every physical read ------------------------------------------------------------------------


def test_should_stop_true_before_the_first_read_is_a_cut_with_no_read() -> None:
    resp = response(answer(HTML, {"Content-Length": str(len(HTML))}))
    reads = Reads(resp)
    with pytest.raises(DeadlineReached):
        fetcher(should_stop=lambda: True)._read_body(resp, 2_000_000, False)
    assert reads.count == 0


@pytest.mark.parametrize("framing", ["length", "chunked", "gzip", "eof"])
def test_should_stop_turning_true_after_the_first_chunk_makes_no_further_read(framing: str) -> None:
    payload = HTML * 4
    if framing == "length":
        raw = answer(payload, {"Content-Length": str(len(payload))})
    elif framing == "chunked":
        raw = answer(chunked(payload), {"Transfer-Encoding": "chunked"})
    elif framing == "gzip":
        coded = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        raw_gz = coded.compress(bytes(range(256)) * 64) + coded.flush()  # incompressible enough: many chunks
        raw = answer(raw_gz, {"Content-Encoding": "gzip", "Content-Length": str(len(raw_gz))})
    else:
        raw = answer(payload, {})
    resp = response(raw)
    reads = Reads(resp)
    with pytest.raises(DeadlineReached):
        fetcher(should_stop=lambda: reads.count >= 1)._read_body(resp, 2_000_000, False)
    assert reads.count == 1


def test_a_guard_denial_raised_by_a_body_read_still_propagates() -> None:
    resp = response(answer(HTML, {"Content-Length": str(len(HTML))}))
    denial = NetworkGuardDenied("Offline test guard blocked socket.connect")

    def deny(count: int) -> None:
        if count >= 2:
            raise denial

    Reads(resp, on_read=deny)
    with pytest.raises(NetworkGuardDenied) as raised:
        fetcher()._read_body(resp, 2_000_000, False)
    assert raised.value is denial


# ---- the fetch path (real _send, robots and fetch_page over the fake socket) ---------------------------------------

PAGE_URL = "http://donor.example/post"


def serve(monkeypatch: pytest.MonkeyPatch, robots: bytes, page: bytes) -> list[FakeSocket]:
    """socket.create_connection answers robots.txt with `robots` and anything else with `page`."""
    made: list[FakeSocket] = []

    def route(sent: bytes) -> bytes:
        return robots if sent.startswith(b"GET /robots.txt ") else page

    def create_connection(*_args: Any, **_kwargs: Any) -> FakeSocket:
        sock = FakeSocket(route)
        made.append(sock)
        return sock

    monkeypatch.setattr(socket, "create_connection", create_connection)
    return made


def page_requests(f: Fetcher) -> list[dict[str, Any]]:
    return [r for r in f.requests if r.get("kind") == "page" and r.get("n") is not None]


ROBOTS_OPEN = answer(b"User-agent: *\nDisallow: /private\n", {"Content-Length": "33"})


def test_fetch_page_reports_a_truncated_page_as_truncated_body(monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, ROBOTS_OPEN, answer(HTML[:100], {"Content-Length": str(len(HTML)),
                                                        "Content-Type": "text/html; charset=utf-8"}))
    result = fetcher().fetch_page(PAGE_URL)
    assert result["outcome"] == "truncated_body" and "body" not in result, {k: v for k, v in result.items()
                                                                              if k != "body"}


def test_fetch_page_with_complete_framing_is_fetched_with_its_exact_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, ROBOTS_OPEN, answer(HTML, {"Content-Length": str(len(HTML)),
                                                  "Content-Type": "text/html; charset=utf-8"}))
    result = fetcher().fetch_page(PAGE_URL)
    assert (result["outcome"], result.get("body")) == ("fetched", HTML)


def test_a_truncated_robots_txt_is_never_read_as_the_origin_s_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = b"User-agent: *\nAllow: /\n" + b"Disallow: /post\n"  # the cut drops the line that refuses the page
    serve(monkeypatch, answer(rules[:23], {"Content-Length": str(len(rules))}),
          answer(HTML, {"Content-Length": str(len(HTML)), "Content-Type": "text/html"}))
    f = fetcher()
    result = f.fetch_page(PAGE_URL)
    assert result["outcome"] != "fetched" and page_requests(f) == [], (result["outcome"], page_requests(f))


def test_fetch_page_cut_by_should_stop_mid_body_raises_and_reads_no_further(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = HTML * 20
    made = serve(monkeypatch, ROBOTS_OPEN, answer(payload, {"Content-Length": str(len(payload)),
                                                            "Content-Type": "text/html"}))

    def stop() -> bool:  # true once the page's socket has served any body byte
        page = [s for s in made if s.sent.startswith(b"GET /post ")]
        return bool(page) and page[0].served[0] > len(answer(b"", {"Content-Length": str(len(payload)),
                                                                   "Content-Type": "text/html"}))

    with pytest.raises(DeadlineReached):
        fetcher(should_stop=stop).fetch_page(PAGE_URL)
    page = [s for s in made if s.sent.startswith(b"GET /post ")][0]
    assert page.served[0] < 200 + 4 * STEP, page.served[0]  # headers plus a chunk or two, never the whole body



# ---- 11.9 (root seq 390): a gzip body without its 8-byte trailer is truncated ---------------------------------------


@pytest.mark.parametrize("cut", [8, 4, 1], ids=["no-trailer", "half-trailer", "one-byte-short"])
@pytest.mark.parametrize("declared", [True, False], ids=["length-of-the-cut-stream", "eof-framed"])
def test_a_gzip_body_missing_its_trailer_is_truncated_body(cut: int, declared: bool) -> None:
    whole = gz(HTML)
    headers = {"Content-Encoding": "gzip", "Content-Type": "text/html"}
    if declared:
        headers["Content-Length"] = str(len(whole) - cut)
    resp = response(answer(whole[:-cut], headers))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("truncated_body", b""), (outcome, len(body))


def test_a_gzip_body_with_its_trailer_is_ok() -> None:
    """Control for the test above."""
    whole = gz(HTML)
    resp = response(answer(whole, {"Content-Encoding": "gzip", "Content-Length": str(len(whole))}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("ok", HTML)
