# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004, sections 11.2 (Fetcher._read_body), 11.8 (late DNS
denial: late_denial, wait_resolvers) and 11.9 (stop at send): the edges the falsifiers
do not pin. Same in-memory fake socket as the falsifier, or an injected resolver, so no network."""

from __future__ import annotations

import gzip
import http.client
import json
import threading
import time
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pagereads.fetch import ByteLedger, DeadlineReached, Fetcher, FetchLimits, RobotsCache
from tests.test_pagereads_body_framing import HTML, PAGE_URL, ROBOTS_OPEN, answer, fetcher, response, serve


def test_bytes_after_the_end_of_a_gzip_stream_inside_its_length_are_unsupported_coding() -> None:
    whole = gzip.compress(HTML) + b"trailing"
    resp = response(answer(whole, {"Content-Encoding": "gzip", "Content-Length": str(len(whole))}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("unsupported_coding", b"")


@pytest.mark.parametrize("bounded", [False, True])
def test_an_over_cap_body_is_still_too_large_however_it_is_framed(bounded: bool) -> None:
    resp = response(answer(HTML[:300], {"Content-Length": str(len(HTML))}))  # cut short, but past the cap first
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 100, False, bounded=bounded)
    assert (outcome, body) == ("too_large", b"")


@pytest.mark.parametrize("bounded", [False, True])
def test_a_robots_read_past_its_cap_is_still_cut_at_its_last_line_break(bounded: bool) -> None:
    rules = b"User-agent: *\nDisallow: /a\n" * 20
    resp = response(answer(rules, {"Content-Length": str(len(rules))}))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 50, True, bounded=bounded)
    assert (outcome, body) == ("ok", rules[:50][:rules[:50].rfind(b"\n") + 1])


def test_a_declared_length_with_no_body_for_a_204_is_ok_and_empty() -> None:
    resp = response(answer(b"", {"Content-Length": "10"}, status="204 No Content"))
    body, outcome, _received, _expanded = fetcher()._read_body(resp, 2_000_000, False)
    assert (outcome, body) == ("ok", b"")


def test_a_truncated_page_is_journaled_as_truncated_body_and_its_body_is_not_returned(
        monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, ROBOTS_OPEN, answer(HTML[:100], {"Content-Length": str(len(HTML)),
                                                        "Content-Type": "text/html"}))
    f = fetcher(body_ledger=ByteLedger(10_000_000))
    record, body = f._send(PAGE_URL, "page", f.limits.max_body_bytes)
    assert (record["outcome"], body, record["bytes"]) == ("truncated_body", None, 0)
    assert f.body_ledger is not None and f.body_ledger.charged == record["received_bytes"] == 100


def test_a_truncated_robots_txt_through_a_shared_cache_is_unreachable_and_not_shared(
        monkeypatch: pytest.MonkeyPatch) -> None:
    rules = b"User-agent: *\nAllow: /\nDisallow: /post\n"
    made = serve(monkeypatch, answer(rules[:23], {"Content-Length": str(len(rules))}),
                 answer(HTML, {"Content-Length": str(len(HTML)), "Content-Type": "text/html"}))
    cache = RobotsCache()
    first, second = fetcher(robots_cache=cache), fetcher(robots_cache=cache)
    assert first.fetch_page(PAGE_URL)["outcome"] == "robots_unreachable"
    assert second.fetch_page(PAGE_URL)["outcome"] == "robots_unreachable"
    assert [s.sent.split(b" ", 2)[1] for s in made] == [b"/robots.txt", b"/robots.txt"]  # asked again, no page


def test_a_stop_mid_body_leaves_the_send_as_a_raise_never_a_recorded_client_error(
        monkeypatch: pytest.MonkeyPatch) -> None:
    payload = HTML * 20
    made = serve(monkeypatch, ROBOTS_OPEN, answer(payload, {"Content-Length": str(len(payload))}))

    def stop() -> bool:
        return any(s.served[0] > 0 for s in made)

    f = fetcher(should_stop=stop)
    with pytest.raises(DeadlineReached):
        f._send(PAGE_URL, "page", f.limits.max_body_bytes)
    assert all(r.get("outcome") != "client_error" for r in f.requests)
    assert f.budget.used == 1  # it was sent, so it stays counted



# ---- 11.8: a resolver's late guard denial is kept (late_denial, wait_resolvers) ------------------------------------

DNS_TIMEOUT_S = 0.2
LATE_S = 0.6


class _LateResolver:
    def __init__(self, error: BaseException | None) -> None:
        self.error, self.done = error, threading.Event()

    def __call__(self, _host: str, _port: int) -> list[str]:
        time.sleep(LATE_S)
        self.done.set()
        if self.error is not None:
            raise self.error
        return ["93.184.216.34"]


def _dns_fetcher(resolver: Any) -> Fetcher:
    return Fetcher(FetchLimits(max_requests=10, per_host_interval_s=0.0, dns_timeout_s=DNS_TIMEOUT_S),
                   resolver=resolver, address_allowed=lambda _address: True, sleep=lambda _s: None)


def test_a_denial_after_the_dns_timeout_keeps_the_timeout_and_is_then_the_late_denial() -> None:
    denial = NetworkGuardDenied("late denial")
    f = _dns_fetcher(_LateResolver(denial))
    started = time.monotonic()
    result = f.fetch_page("http://donor.example/post")
    assert time.monotonic() - started < LATE_S
    assert result["outcome"] == "dns_unresolved"
    assert [r.get("dns_error") for r in f.requests] == ["timeout"]
    assert f.late_denial() is None and f.wait_resolvers(0.0) is False  # still running, nothing yet
    assert f.wait_resolvers(5.0) is True
    assert f.late_denial() is denial


def test_a_resolver_that_only_sleeps_past_the_timeout_leaves_no_late_denial() -> None:
    f = _dns_fetcher(_LateResolver(None))
    assert f.fetch_page("http://donor.example/post")["outcome"] == "dns_unresolved"
    assert f.wait_resolvers(5.0) is True
    assert f.late_denial() is None


def test_a_denial_within_the_dns_timeout_is_raised_and_never_also_a_late_denial() -> None:
    denial = NetworkGuardDenied("in time")

    def deny(_host: str, _port: int) -> list[str]:
        raise denial

    f = _dns_fetcher(deny)
    with pytest.raises(NetworkGuardDenied) as raised:
        f.fetch_page("http://donor.example/post")
    assert raised.value is denial
    assert f.wait_resolvers(5.0) is True and f.late_denial() is None


def test_only_the_first_late_denial_is_kept() -> None:
    first, second = NetworkGuardDenied("first"), NetworkGuardDenied("second")
    resolver = _LateResolver(first)
    f = _dns_fetcher(resolver)
    f.fetch_page("http://one.example/post")
    assert f.wait_resolvers(5.0)
    resolver.error = second
    f.fetch_page("http://two.example/post")
    assert f.wait_resolvers(5.0)
    assert f.late_denial() is first


# ---- 11.9: a stop seen once the connection is built sends nothing --------------------------------------------------


def test_a_stop_at_send_time_is_journaled_uncounted_and_sends_nothing(monkeypatch: pytest.MonkeyPatch,
                                                                       tmp_path: Any) -> None:
    built = threading.Event()
    real_init = http.client.HTTPConnection.__init__

    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        built.set()

    monkeypatch.setattr(http.client.HTTPConnection, "__init__", init)
    made = serve(monkeypatch, ROBOTS_OPEN, answer(HTML, {"Content-Length": str(len(HTML))}))
    log = tmp_path / "requests.jsonl"
    f = fetcher(should_stop=built.is_set, log_path=log)
    with pytest.raises(DeadlineReached):
        f.fetch_page(PAGE_URL)
    assert made == [] and f.budget.used == 0
    assert [(r["n"], r["outcome"], r["cut_phase"]) for r in f.requests] == [(None, "deadline_cut", "send")]
    assert [json.loads(line)["phase"] for line in log.read_text().splitlines()] == ["sending", "done"]
