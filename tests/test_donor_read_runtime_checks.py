# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 11.9 (root seq 390/391): stop checks after every wait and
construction and before parser start and send. Written before the fix.

No socket: socket.create_connection is replaced by an in-memory socket (as in test_pagereads_body_framing.py), the
resolver and address policy are injected, and the parser child is real (no network). Every wait is bounded.

Assumptions beyond the rules (listed in the falsifier's report):
- The page connection is an http.client.HTTPConnection (subclass) whose request() sends; a test can observe its
  construction and its request() through http.client.HTTPConnection.__init__ / .request.
- A parser child is launched through subprocess.Popen looked up at call time (recorded by replacing it).
- A cancelled session's join() returns None.
"""

from __future__ import annotations

import dataclasses
import http.client
import io
import socket
import subprocess
import threading
import time
from typing import Any

import pytest

from linkscope.pagereads.fetch import DeadlineReached, Fetcher, FetchLimits
from tests.donor_read_session_fakes import (
    EXECUTOR_PREFIX,
    Book,
    FakeClock,
    call_with_timeout,
    comment,
    donor,
    html,
    new_session,
    offer,
    start_and_bind,
)

C0 = 1000.0
CLIENT = "client.example"
PAGE = html(comment("https://client.example/services"))


def answer(body: bytes, headers: dict[str, str], status: str = "200 OK") -> tuple[bytes, int]:
    head = (f"HTTP/1.1 {status}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n").encode()
    return head + body, len(head)


class _HeldBody(io.RawIOBase):
    """Serves the headers, then holds the body until `release` is set (bounded)."""

    def __init__(self, data: bytes, head: int, hold: threading.Event | None, holding: threading.Event) -> None:
        self.data, self.head, self.pos, self.hold, self.holding = data, head, 0, hold, holding

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self.pos >= self.head and self.hold is not None and not self.hold.is_set():
            self.holding.set()
            self.hold.wait(20.0)
        end = self.head if self.pos < self.head else len(self.data)
        n = min(len(buffer), end - self.pos)
        buffer[:n] = self.data[self.pos:self.pos + n]
        self.pos += n
        return n


class _Socket:
    def __init__(self, route: Any) -> None:
        self.route, self.sent = route, bytearray()

    def makefile(self, *_args: Any, **_kwargs: Any) -> io.BufferedReader:
        return io.BufferedReader(self.route(bytes(self.sent)), buffer_size=64)

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def settimeout(self, _value: Any) -> None:
        pass

    def setsockopt(self, *_args: Any) -> None:
        pass

    def close(self) -> None:
        pass


def _fetcher_factory(limits: Any, *, should_stop: Any = None, deadline_remaining: Any = None) -> Fetcher:
    return Fetcher(dataclasses.replace(limits, per_host_interval_s=0.0), resolver=lambda _h, _p: ["93.184.216.34"],
                   address_allowed=lambda _address: True, sleep=lambda _s: None, should_stop=should_stop,
                   deadline_remaining=deadline_remaining)


@pytest.fixture
def popens(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    made: list[Any] = []
    real = subprocess.Popen

    class Recorded(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return made


def test_a_cancel_during_a_blocked_body_then_its_bytes_start_no_parser(monkeypatch: pytest.MonkeyPatch,
                                                                         popens: list[Any]) -> None:
    release, holding = threading.Event(), threading.Event()
    page, head = answer(PAGE, {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(PAGE))})
    robots, robots_head = answer(b"", {"Content-Length": "0"}, "404 Not Found")

    def route(sent: bytes) -> io.RawIOBase:
        if sent.startswith(b"GET /robots.txt "):
            return _HeldBody(robots, robots_head, None, threading.Event())
        return _HeldBody(page, head, release, holding)

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: _Socket(route))
    book = Book(FakeClock(C0), threads=1)
    book.fetcher_factory = _fetcher_factory  # type: ignore[method-assign]
    book.passthrough = True  # the real read_whole_document, so a read past the cancel would start a real parser
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, [donor("held.example", url="http://held.example/post")])  # http: the fake socket has no TLS
    try:
        assert holding.wait(10.0), "the page body was never read"
        run.session.cancel("collect_failed")
        release.set()  # the body's bytes now arrive
        ends = time.monotonic() + 15.0
        while [t for t in threading.enumerate() if t.name.startswith(EXECUTOR_PREFIX)] \
                and time.monotonic() < ends:
            time.sleep(0.02)
        assert call_with_timeout(run.session.join, "join()") is None
    finally:
        release.set()
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    workers = [p for p in popens if "--worker" in [str(a) for a in p.args]]
    assert workers == [], f"a parser started after cancel(): {[p.pid for p in workers]}"


def test_a_stop_during_connection_construction_sends_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    built, requested, connected = threading.Event(), [], []
    real_init = http.client.HTTPConnection.__init__

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        built.set()  # from here on the caller has stopped

    def request(self: Any, *args: Any, **kwargs: Any) -> None:
        requested.append(args)
        raise AssertionError("request() called after the stop")

    monkeypatch.setattr(http.client.HTTPConnection, "__init__", init)
    monkeypatch.setattr(http.client.HTTPConnection, "request", request)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: connected.append(a) or _Socket(None))
    fetcher = Fetcher(FetchLimits(max_requests=10, per_host_interval_s=0.0),
                      resolver=lambda _h, _p: ["93.184.216.34"], address_allowed=lambda _a: True,
                      sleep=lambda _s: None, should_stop=built.is_set)
    with pytest.raises(DeadlineReached):
        fetcher.fetch_page("http://donor.example/post")
    assert requested == [] and connected == []
