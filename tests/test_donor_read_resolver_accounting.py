# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 13.3 (S3, root recheck 2): `unresolved_resolvers` counts
the actual pending owned resolver threads (counted under the Fetcher's lock), not the fetchers whose wait returned
False. One worker, one Fetcher, three DNS timeouts whose resolver threads are still running at close: the accounting
says 3 (and abandoned_threads 0), the pipeline's conservative incomplete outcome carries the true count, a safely
reconciled DNS timeout stays ordinary and an earlier primary error keeps precedence. Written before the fix.

Root's reproducer, as a session on a fake run clock with one real Fetcher and an injected resolver that blocks until
released (no socket, no name lookup); the pipeline variant uses the real fetchers of test_donor_read_quiescence.py.
Every wait is bounded and every blocked resolver is released at the end.

Assumptions beyond the contract's names (listed in the falsifier's report): session.accounting() has
"unresolved_resolvers" and "abandoned_threads"; the incomplete run names the count either in a donor_reads RunLog
record (key unresolved_resolvers) or as `unresolved_resolvers=<n>` in the error text (as the pipeline words it today);
the Fetcher's pending resolver threads are Fetcher._resolvers under Fetcher._resolver_lock.
"""

from __future__ import annotations

import dataclasses
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from linkscope.pagereads.fetch import Fetcher
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.donor_reads import POLICY, DonorReadSession
from linkscope.pipeline.status import ResultStatus
from tests.donor_read_fakes import FakeClock
from tests.offline_ahrefs import block_sockets
from tests.test_donor_read_quiescence import (
    C0,
    RealFetchers,
    SlowResolver,
    _donor_read_records,
    _install,
    _not_a_success,
    _run,
)

SUBJECT = "client.example"
PENDING = 3


class StepClock:
    """A settable monotonic clock (real time never moves it)."""

    now = 0.0

    def __call__(self) -> float:
        return self.now


class ResolverBlock:
    """A resolver that blocks until released, then answers (so the late answer is simply dropped)."""

    def __init__(self) -> None:
        self.release, self.calls, self.lock = threading.Event(), 0, threading.Lock()

    def __call__(self, host: str, port: int) -> list[str]:
        with self.lock:
            self.calls += 1
        assert self.release.wait(10.0), "the test never released the resolver"
        return ["8.8.8.8"]


def _pending(fetcher: Fetcher) -> int:
    with fetcher._resolver_lock:
        return len(fetcher._resolvers)


def _session_with_three_dns_timeouts(resolver: ResolverBlock) -> tuple[DonorReadSession, list[Fetcher], StepClock]:
    """One worker, one Fetcher, three donors: each lookup outlives the DNS timeout, so each fetch ends dns_unresolved
    while its resolver thread is still running."""
    clock, fetchers = StepClock(), []

    def factory(limits: Any, **kwargs: Any) -> Fetcher:
        fetcher = Fetcher(dataclasses.replace(limits, dns_timeout_s=0.01), resolver=resolver, **kwargs)
        fetchers.append(fetcher)
        return fetcher

    session = DonorReadSession(POLICY, deadline=RunDeadline(duration=300, clock=clock), reserve_s=30,
                               approved_subjects=[SUBJECT], fetcher_factory=factory,
                               executor_factory=lambda workers: ThreadPoolExecutor(max_workers=1))
    session.start()
    session.bind_wave([SUBJECT], threading.Event())
    session.offer(0, SUBJECT, [json.dumps({"is_spam": False, "root_name_source": f"donor{i}.example",
                                           "url_from": f"https://donor{i}.example/page"}) for i in range(PENDING)])
    return session, fetchers, clock


def test_one_fetcher_with_three_dns_timeouts_still_running_reports_three() -> None:
    resolver = ResolverBlock()
    session = None
    try:
        session, fetchers, clock = _session_with_three_dns_timeouts(resolver)
        session.join()
        clock.now = 299.99  # only 0.01 s of the global budget is left: close cannot wait the resolvers out
        session.close()
        assert len(fetchers) == 1, "the recipe needs one worker with one Fetcher"
        actual = _pending(fetchers[0])
        counts = session.accounting()
        assert (actual, counts["abandoned_threads"]) == (PENDING, 0), "the recipe did not leave 3 resolvers pending"
        assert counts["unresolved_resolvers"] == actual, counts
    finally:
        resolver.release.set()
        if session is not None:
            for fetcher in fetchers:
                assert fetcher.wait_resolvers(5.0)
            session.close()


def test_resolvers_that_end_within_closes_bound_are_reconciled_and_counted_as_none() -> None:
    """Control: the budget is intact, close waits the three resolvers out (they are released a moment later), so
    nothing is unresolved and the timeouts stay ordinary dns_unresolved rows."""
    resolver = ResolverBlock()
    session = None
    try:
        session, fetchers, _clock = _session_with_three_dns_timeouts(resolver)
        result = session.join()
        assert sorted(r["outcome"] for r in result.rows) == ["unavailable:dns_unresolved"] * PENDING
        assert _pending(fetchers[0]) == PENDING
        threading.Timer(0.3, resolver.release.set).start()
        session.close()
        counts = session.accounting()
        assert (_pending(fetchers[0]), counts["unresolved_resolvers"], counts["abandoned_threads"]) == (0, 0, 0)
        assert session.denial is None
    finally:
        resolver.release.set()
        if session is not None:
            session.close()


# ---- the pipeline: conservative incomplete, with the true count ---------------------------------------------------


@pytest.fixture
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class RecordingFetchers(RealFetchers):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.made: list[Fetcher] = []

    def factory(self, *args: Any, **kwargs: Any) -> Fetcher:
        fetcher = super().factory(*args, **kwargs)
        self.made.append(fetcher)
        return fetcher


def test_the_incomplete_run_reports_the_actual_number_of_pending_resolver_threads(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _offline: None) -> None:
    clock = FakeClock(C0)
    resolver = SlowResolver(deny=True)
    fetchers = RecordingFetchers(resolver, clock, left_s=0.01)
    _install(monkeypatch, fetchers, clock, before_classify=fetchers.squeeze)
    try:
        result = _run(tmp_path)
        pending = sum(_pending(fetcher) for fetcher in fetchers.made)
    finally:
        resolver.release.set()
    assert len(fetchers.made) >= 2 and pending > len(fetchers.made), (len(fetchers.made), pending)
    assert not isinstance(result, BaseException), result
    assert _not_a_success(result)
    named = [r.get("unresolved_resolvers") for r in _donor_read_records(result)]
    assert pending in named or f"unresolved_resolvers={pending}" in str(result.error), \
        (pending, named, result.error)


def test_a_primary_error_keeps_precedence_over_unresolved_resolvers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _offline: None) -> None:
    clock = FakeClock(C0)
    resolver = SlowResolver(deny=True)
    fetchers = RecordingFetchers(resolver, clock, left_s=0.01)
    _install(monkeypatch, fetchers, clock, before_classify=fetchers.squeeze, classify_fails=True)
    try:
        result = _run(tmp_path)
    finally:
        resolver.release.set()
    assert not isinstance(result, BaseException), result
    assert result.status is ResultStatus.FAILED and "synthetic classify failure" in str(result.error), result.error


def test_a_dns_timeout_that_ends_within_closes_bound_keeps_the_run_ordinary(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _offline: None) -> None:
    clock = FakeClock(C0)
    resolver = SlowResolver(deny=False, hold_s=0.8)
    fetchers = RecordingFetchers(resolver, clock, left_s=None)
    _install(monkeypatch, fetchers, clock, before_classify=fetchers.squeeze)
    result = _run(tmp_path)
    assert not isinstance(result, BaseException), result
    assert result.status in (ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS), (result.status, result.error)
    assert all(_pending(fetcher) == 0 for fetcher in fetchers.made)
