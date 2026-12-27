# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 11.8 (B5, root F4): a guard denial that a resolver raises
after the DNS timeout is never lost as dns_unresolved or site availability; it is fatal at the owning session
boundary, at the latest when the session joins or closes, without waiting beyond the declared budgets. A resolver
that only sleeps (a genuine DNS timeout) keeps its dns_unresolved outcome. Written before the fix.

A real DonorReadSession and a real Fetcher with an injected delayed resolver (no socket, no name lookup); the run
deadline is on a fake clock. Every wait is bounded.

Assumptions beyond the rules (listed in the falsifier's report): the fetcher factory may lower dns_timeout_s (0.2 s
here) and the per-host interval (0); the denial surfaces as the NetworkGuardDenied raised by join() or close().
"""

from __future__ import annotations

import dataclasses
import threading
import time
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pagereads.fetch import Fetcher
from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    call_with_timeout,
    eligible_donors,
    field,
    new_session,
    offer,
    rows,
    start_and_bind,
)

C0 = 1000.0
CLIENT = "client.example"
DNS_TIMEOUT_S = 0.2
LATE_S = 0.6
MARKER = "late resolver denial (test marker)"


class LateResolver:
    """Answers after the DNS timeout: a guard denial (deny=True) or an address (a slow, genuine resolver)."""

    def __init__(self, *, deny: bool) -> None:
        self.deny, self.done, self.calls = deny, threading.Event(), 0

    def __call__(self, host: str, port: int) -> list[str]:
        self.calls += 1
        time.sleep(LATE_S)
        self.done.set()
        if self.deny:
            raise NetworkGuardDenied(MARKER)
        return ["93.184.216.34"]


def _session(resolver: LateResolver) -> Any:
    book = Book(FakeClock(C0), threads=1)

    def factory(limits: Any, *, should_stop: Any = None, deadline_remaining: Any = None) -> Fetcher:
        return Fetcher(dataclasses.replace(limits, dns_timeout_s=DNS_TIMEOUT_S, per_host_interval_s=0.0),
                       resolver=resolver, address_allowed=lambda _address: True, sleep=lambda _s: None,
                       should_stop=should_stop, deadline_remaining=deadline_remaining)

    book.fetcher_factory = factory  # type: ignore[method-assign]
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, eligible_donors("dns", 1))
    return run


def test_a_guard_denial_after_the_dns_timeout_fails_the_session_at_join_or_close() -> None:
    resolver = LateResolver(deny=True)
    run = _session(resolver)
    assert resolver.done.wait(10.0), "the resolver never ran"
    time.sleep(0.3)  # the denial has now been raised in the resolver's thread
    started, raised = time.monotonic(), None
    result = None
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=20.0)
    except NetworkGuardDenied as error:
        raised = error
    try:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    except NetworkGuardDenied as error:
        raised = raised or error
    took = time.monotonic() - started
    outcomes = [field(r, "outcome") for r in rows(result)] if result is not None else None
    assert raised is not None and MARKER in str(raised), \
        f"the late guard denial was lost (join returned rows {outcomes})"
    assert took < 10.0, took


def test_a_genuine_dns_timeout_keeps_dns_unresolved() -> None:
    """Control: a resolver that only sleeps past the timeout is the site's DNS failing, never a denial."""
    resolver = LateResolver(deny=False)
    run = _session(resolver)
    assert resolver.done.wait(10.0)
    time.sleep(0.3)
    result = call_with_timeout(run.session.join, "join()", timeout=20.0)
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    assert [field(r, "outcome") for r in rows(result)] == ["unavailable:dns_unresolved"], rows(result)
    assert field(result, "status") == "complete"


@pytest.mark.parametrize("deny", [True, False], ids=["denial", "genuine"])
def test_fetch_page_itself_stays_bounded_by_the_dns_timeout(deny: bool) -> None:
    """The fetch never waits for a late resolver: it returns within the DNS bound either way."""
    resolver = LateResolver(deny=deny)
    fetcher = Fetcher(dataclasses.replace(_limits(), dns_timeout_s=DNS_TIMEOUT_S),
                      resolver=resolver, address_allowed=lambda _address: True, sleep=lambda _s: None)
    started = time.monotonic()
    try:
        outcome = fetcher.fetch_page("https://dns-0.example/post-0")["outcome"]
    except NetworkGuardDenied:
        outcome = "raised"
    assert time.monotonic() - started < LATE_S, "the fetch waited for the late resolver"
    assert outcome in ("dns_unresolved", "raised"), outcome
    resolver.done.wait(5.0)


def _limits() -> Any:
    from linkscope.pagereads.fetch import FetchLimits

    return FetchLimits(max_requests=10, per_host_interval_s=0.0)
