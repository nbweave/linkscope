# -*- coding: utf-8 -*-
"""Falsifiers for contract LIVE-DONOR-READS-20261004 sections 12.4 (Q4, atomic late commit) and 12.6 (Q6, quiescence
before acceptance). Written before the fix.

Q4: session level, fake clock and fake transport (tests/donor_read_session_fakes.py); the DOM reading runs in
its real isolated child. A row whose result is committed at or after stop_at (min(S + 90, deadline_at - R) on the
deadline's clock) is unavailable:donor_window_late with no nodes, whatever join's timing.

Q6: the full pipeline on the recorded vendor fixture (block_sockets), the real session through its contract
injection points (fetcher_factory and clock overridden), a fake run clock. Before anything is published, the session
is closed within the original clock; if any owned work is then unresolved (a worker thread still running, i.e.
abandoned_threads > 0, or a resolver thread still running, i.e. wait_resolvers returned False) the run fails
conservatively instead of publishing success; a late denial taken at close fails the run; an earlier primary error
keeps precedence; a DNS timeout whose resolver ends within close's bound stays ordinary.

Assumptions beyond the contract's names (listed in the falsifier's report):
- "fails conservatively" is a returned PipelineResult whose status is not SUCCESS or SUCCESS_WITH_WARNINGS (FAILED
  or REQUIRES_REVIEW), or a raised exception; the donor_reads RunLog record is read through result.log.records()
  (event "donor_reads", the session's accounting key `abandoned_threads`), so that test needs a returned result;
- the runner builds its RunDeadline as linkscope.pipeline.runner.RunDeadline() (replaced with one on the fake clock, as
  test_donor_read_late_guard_pipeline.py does) and runs classify as linkscope.pipeline.runner.run_classify;
- only 0.01 s of the global budget remains when the pipeline closes the session (the clock is advanced there), so
  close's bound is min(CLOSE_WAIT_S, 0.01 s); a thread released later is still running when close stops waiting.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pagereads.fetch import DeadlineReached, Fetcher
from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from tests import donor_read_session_fakes as fakes
from tests.donor_read_fakes import (
    CLIENT,
    POLICY_ID,
    RIVALS,
    WAIT,
    FakeClock,
    RecordingTransport,
    SessionRecord,
    install_spy_session,
    live_source,
    pipeline_settings,
)
from tests.donor_read_session_fakes import (
    Book,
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
from tests.offline_ahrefs import block_sockets

LATE = "unavailable:donor_window_late"
C0 = 1000.0
SUCCESSES = (ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS)


# ======================================================================================================================
# Q4: a row is committed only inside the window
# ======================================================================================================================


def _commit_before_join(run: Any) -> None:
    """Wait until the worker has committed its row (so join's own timing cannot decide the outcome)."""
    run.book.wait_entered(1)
    end = time.monotonic() + WAIT
    while run.session.accounting()["in_flight"] and time.monotonic() < end:
        time.sleep(0.01)
    assert run.session.accounting()["in_flight"] == 0, "the row was never committed"


def _join_after_commit(run: Any) -> Any:
    _commit_before_join(run)
    try:
        return call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)


def _one_row_session(book: Book, name: str) -> tuple[Any, dict[str, Any]]:
    row = donor(f"{name}.example", "/post")
    book.pages[row["url_from"]] = Page(body=html(comment("https://client.example/services")))
    run = new_session(book, [fakes_client()], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, [row])
    return _join_after_commit(run), row


def fakes_client() -> str:
    return "client.example"


def _admitted(result: Any, row: dict[str, Any]) -> dict[Any, Any]:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    raw = {"client": {"domain": fakes_client(), "donors": [row]}, "competitors": []}
    return admitted_page_evidence(result, raw)[0]


def _reader_advancing(book: Book, seconds: float) -> Callable[..., Any]:
    """A real DOM parse, then the deadline clock moves on, then the reader returns (before join looks)."""
    def reader(*args: Any, **kwargs: Any) -> Any:
        reading = fakes.dom().read_whole_document(*args, **kwargs)
        book.clock.advance(seconds)
        return reading

    return reader


@pytest.mark.parametrize("advance", [90.0, 91.0], ids=["exactly-stop_at", "past-stop_at"])
def test_a_read_that_returns_at_or_after_stop_at_is_committed_late_with_no_nodes(advance: float) -> None:
    book = Book(FakeClock(C0), threads=1)
    book.reader = _reader_advancing(book, advance)  # type: ignore[method-assign]
    result, row = _one_row_session(book, "late-read")
    only = rows(result)[0]
    assert field(only, "outcome") == LATE, (field(only, "outcome"), field(only, "nodes"))
    assert field(only, "nodes", []) == []
    assert _admitted(result, row) == {}


def test_a_fetch_answer_that_arrives_at_or_after_stop_at_is_committed_late() -> None:
    book = Book(FakeClock(C0), threads=1)
    book.on_fetched = lambda _number, _fetcher: book.clock.advance(91.0)
    row = donor("late-http.example", "/post")
    book.pages[row["url_from"]] = Page(answer={"outcome": "http_error", "status": 404})
    run = new_session(book, [fakes_client()], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, [row])
    result = _join_after_commit(run)
    assert field(rows(result)[0], "outcome") == LATE, field(rows(result)[0], "outcome")


def test_a_read_that_returns_inside_the_window_is_committed_and_admitted() -> None:
    """Control: 89 s after S is still inside the window."""
    book = Book(FakeClock(C0), threads=1)
    book.reader = _reader_advancing(book, 89.0)  # type: ignore[method-assign]
    result, row = _one_row_session(book, "timely-read")
    only = rows(result)[0]
    assert field(only, "outcome") == "read_whole", field(only, "outcome")
    assert len(_admitted(result, row)) == 1


def test_a_read_with_no_clock_movement_is_committed_and_admitted() -> None:
    """Control: the plain path (the shared fake's real reading per input)."""
    result, row = _one_row_session(Book(FakeClock(C0), threads=1), "plain-read")
    assert field(rows(result)[0], "outcome") == "read_whole"
    assert len(_admitted(result, row)) == 1


# ======================================================================================================================
# Q6: the pipeline's quiescence before acceptance
# ======================================================================================================================

MARKER = "late guard denial at close (test marker)"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class Blocking:
    """Every donor fetch ignores stop and stays in flight until released (a worker the pipeline cannot stop). Once
    four are in, the run clock moves 95 s on (the window has closed); squeeze() then leaves only `left_s` seconds of
    the global budget (called when classify starts, i.e. before the pipeline closes the session). A released fetch
    meets a guard denial (the first one) or ends as a cut."""

    WORKERS = 4

    def __init__(self, clock: FakeClock, *, left_s: float | None, deny: bool = True) -> None:
        self.clock, self.left_s, self.deny, self.deadline = clock, left_s, deny, None
        self.release, self.denied = threading.Event(), threading.Event()
        self.cond, self.entered, self.first = threading.Condition(), 0, True

    def factory(self, *args: Any, **kwargs: Any) -> Any:
        guard = self

        class Fetcher:
            budget: Any = None
            should_stop: Any = None
            deadline_remaining: Any = None
            body_ledger: Any = None

            def fetch_page(self, url: str, chain: Any = None) -> dict[str, Any]:
                with guard.cond:
                    guard.entered += 1
                    guard.cond.notify_all()
                    if guard.entered == 1:  # the first waits (bounded) for the other workers to be in flight
                        guard.cond.wait_for(lambda: guard.entered >= guard.WORKERS, timeout=3.0)
                        guard.clock.advance(95.0)  # past S + 90: join() returns at stop_at with these rows late
                guard.release.wait(WAIT * 3)
                with guard.cond:
                    first, guard.first = guard.first, False
                if first and guard.deny:
                    guard.denied.set()
                    raise NetworkGuardDenied(MARKER)
                raise DeadlineReached

        return Fetcher()

    def squeeze(self) -> None:
        assert self.entered >= 1, "no donor fetch was in flight at classify"
        if self.left_s is not None and self.deadline is not None:
            self.clock.advance(self.deadline.deadline_at - self.left_s - self.clock())


def _install(monkeypatch: pytest.MonkeyPatch, guard: Any, clock: FakeClock,
             before_classify: Callable[[], None] | None = None, classify_fails: bool = False) -> SessionRecord:
    def make_deadline() -> RunDeadline:
        made = RunDeadline(clock=clock)
        if hasattr(guard, "deadline"):
            guard.deadline = made
        return made

    monkeypatch.setattr(runner_module, "RunDeadline", make_deadline)
    record = SessionRecord()
    install_spy_session(monkeypatch, record,
                        overrides=lambda original: {"fetcher_factory": guard.factory, "clock": clock})
    real = runner_module.run_classify

    def classify(*args: Any, **kwargs: Any) -> Any:
        if before_classify is not None:
            before_classify()
        if classify_fails:
            from linkscope.pipeline.stages import PipelineError

            raise PipelineError("synthetic classify failure (primary)")
        return real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_classify", classify)
    return record


def _run(tmp: Path) -> Any:
    try:
        return run_pipeline(CLIENT, list(RIVALS), pipeline_settings(POLICY_ID), outdir=tmp,
                            source=live_source(RecordingTransport()), run_id="ldr-quiesce", stop_after="classify")
    except BaseException as error:  # noqa: BLE001 - a conservative failure may also be a raise
        return error


def _not_a_success(result: Any) -> bool:
    return isinstance(result, BaseException) or result.status not in SUCCESSES


def _donor_read_records(result: Any) -> list[dict[str, Any]]:
    return [r for r in result.log.records() if r.get("event") == "donor_reads"]


def test_four_workers_still_running_when_the_budget_is_gone_do_not_publish_a_success(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(C0)
    guard = Blocking(clock, left_s=0.01)
    _install(monkeypatch, guard, clock, before_classify=guard.squeeze)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.entered >= Blocking.WORKERS, f"the recipe did not run ({guard.entered} fetches in flight)"
    detail = result if isinstance(result, BaseException) else (result.status, result.error)
    assert _not_a_success(result), f"published a success with unresolved workers: {detail}"


def test_the_donor_reads_log_entry_counts_the_abandoned_threads(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(C0)
    guard = Blocking(clock, left_s=0.01)
    _install(monkeypatch, guard, clock, before_classify=guard.squeeze)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.entered >= Blocking.WORKERS
    assert not isinstance(result, BaseException), result
    abandoned = [r.get("abandoned_threads") for r in _donor_read_records(result)]
    assert Blocking.WORKERS in abandoned, \
        f"no donor_reads entry counts the abandoned threads: {_donor_read_records(result)}"


def test_a_late_denial_that_a_released_worker_raises_during_close_fails_the_run(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Close waits (the budget is intact) and takes the denial the released worker meets: the run fails."""
    clock = FakeClock(C0)
    guard = Blocking(clock, left_s=None)

    def release_soon() -> None:
        assert guard.entered >= 1, "no donor fetch was in flight at classify"
        threading.Timer(0.3, guard.release.set).start()

    _install(monkeypatch, guard, clock, before_classify=release_soon)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.denied.wait(WAIT), "the late worker never met its denial"
    detail = result if isinstance(result, BaseException) else (result.status, result.error)
    assert _not_a_success(result), f"published a success after a late denial: {detail}"


def test_workers_that_end_within_closes_bound_without_a_denial_stay_ordinary(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the budget is intact, the workers are released during close and end as a cut: no failure."""
    clock = FakeClock(C0)
    guard = Blocking(clock, left_s=None, deny=False)

    def release_soon() -> None:
        assert guard.entered >= 1, "no donor fetch was in flight at classify"
        threading.Timer(0.3, guard.release.set).start()

    _install(monkeypatch, guard, clock, before_classify=release_soon)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.entered >= Blocking.WORKERS
    assert not isinstance(result, BaseException), result
    assert result.status in SUCCESSES, (result.status, result.error)


def test_an_earlier_primary_error_keeps_precedence_over_unresolved_workers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(C0)
    guard = Blocking(clock, left_s=0.01)
    _install(monkeypatch, guard, clock, before_classify=guard.squeeze, classify_fails=True)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.entered >= 1
    assert not isinstance(result, BaseException), result
    assert result.status is ResultStatus.FAILED
    assert result.error and "synthetic classify failure" in result.error, result.error


# ---- the real Fetcher's resolver threads --------------------------------------------------------------------------


class SlowResolver:
    """Every lookup outlives the DNS timeout; once released it raises a guard denial (deny) or answers (genuine)."""

    def __init__(self, *, deny: bool, hold_s: float | None = None) -> None:
        self.deny, self.hold_s, self.release = deny, hold_s, threading.Event()
        self.calls, self.lock = 0, threading.Lock()

    def __call__(self, host: str, port: int) -> list[str]:
        with self.lock:
            self.calls += 1
        if self.hold_s is not None:
            time.sleep(self.hold_s)
        else:
            self.release.wait(WAIT * 3)
        if self.deny:
            raise NetworkGuardDenied(MARKER)
        return ["93.184.216.34"]


class RealFetchers:
    """The pipeline's fetchers are real `Fetcher`s with the injected slow resolver and a short DNS timeout; the
    clock moves to `left_s` before the global end when the first fetch returns (as in Blocking)."""

    def __init__(self, resolver: SlowResolver, clock: FakeClock, *, left_s: float | None) -> None:
        self.resolver, self.clock, self.left_s, self.deadline = resolver, clock, left_s, None

    def factory(self, limits: Any, *, should_stop: Any = None, deadline_remaining: Any = None) -> Fetcher:
        return Fetcher(dataclasses.replace(limits, dns_timeout_s=0.2, per_host_interval_s=0.0),
                       resolver=self.resolver, address_allowed=lambda _address: True, sleep=lambda _s: None,
                       should_stop=should_stop, deadline_remaining=deadline_remaining)

    def squeeze(self) -> None:
        assert self.resolver.calls >= 1, "no resolver was started"
        if self.left_s is not None and self.deadline is not None:
            self.clock.advance(self.deadline.deadline_at - self.left_s - self.clock())


def _real_install(monkeypatch: pytest.MonkeyPatch, fetchers: RealFetchers, clock: FakeClock) -> None:
    _install(monkeypatch, fetchers, clock, before_classify=fetchers.squeeze)


def test_a_resolver_thread_still_running_when_the_budget_is_gone_does_not_publish_a_success(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(C0)
    resolver = SlowResolver(deny=True)
    fetchers = RealFetchers(resolver, clock, left_s=0.01)
    _real_install(monkeypatch, fetchers, clock)
    try:
        result = _run(tmp_path)
    finally:
        resolver.release.set()
    assert resolver.calls >= 1, "the recipe did not run (no resolver)"
    detail = result if isinstance(result, BaseException) else (result.status, result.error)
    assert _not_a_success(result), f"published a success with resolver threads still running: {detail}"


def test_a_dns_timeout_whose_resolver_ends_within_closes_bound_stays_ordinary(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the same real fetchers with a genuine slow resolver (no denial) and the budget intact: close waits for
    the resolvers, which end, and the run is not failed for it."""
    clock = FakeClock(C0)
    resolver = SlowResolver(deny=False, hold_s=0.8)
    fetchers = RealFetchers(resolver, clock, left_s=None)
    _real_install(monkeypatch, fetchers, clock)
    result = _run(tmp_path)
    assert resolver.calls >= 1
    assert not isinstance(result, BaseException), result
    assert result.status in SUCCESSES, (result.status, result.error)
