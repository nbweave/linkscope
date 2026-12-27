# -*- coding: utf-8 -*-
"""Implementer tests for contract LIVE-DONOR-READS-20261004 section 13.3: Fetcher.pending_resolvers() counts the
tracked resolver threads still running (under the resolver lock), and ends at zero once they have ended."""

from __future__ import annotations

from linkscope.pagereads.fetch import Fetcher, FetchLimits
from tests.test_donor_read_resolver_accounting import ResolverBlock


def _fetcher(resolver: ResolverBlock) -> Fetcher:
    return Fetcher(FetchLimits(max_requests=5, dns_timeout_s=0.01), resolver=resolver)


def test_pending_resolvers_counts_every_timed_out_lookup_thread_not_one_per_fetcher() -> None:
    resolver = ResolverBlock()
    fetcher = _fetcher(resolver)
    try:
        assert fetcher.pending_resolvers() == 0
        for i in range(3):
            _answer, info = fetcher._resolve(f"donor{i}.example", 443)
            assert info["dns_error"] == "timeout"
        assert fetcher.pending_resolvers() == 3
        assert fetcher.wait_resolvers(0.0) is False and fetcher.pending_resolvers() == 3
    finally:
        resolver.release.set()
        assert fetcher.wait_resolvers(5.0)
    assert fetcher.pending_resolvers() == 0


def test_pending_resolvers_is_zero_after_lookups_that_answered_in_time() -> None:
    resolver = ResolverBlock()
    resolver.release.set()
    fetcher = Fetcher(FetchLimits(max_requests=5, dns_timeout_s=5.0), resolver=resolver)
    assert fetcher._resolve("donor.example", 443)[0] == ["8.8.8.8"]
    assert fetcher.wait_resolvers(5.0) and fetcher.pending_resolvers() == 0
