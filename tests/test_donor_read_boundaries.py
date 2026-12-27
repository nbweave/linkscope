# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004, sections 11.3 (the window is a hard boundary) and 11.4 (honest
labels) for DonorReadSession. Written from the contract before the fix.

Fake clock (RunDeadline on it), the fake transport of tests/donor_read_session_fakes.py, no socket. A
"straggler" is a fetch that ignores should_stop() and stays in flight until the test releases it. One test also runs
the real parser child (no network) to see the session's own parser killed at stop_at. Every wait is bounded; a code
that misses a bound fails here instead of hanging, and each test then unblocks itself.

Note: section 11.3 replaces 10's "join() waits until stop_at + 10 s and discards (join_timeout)"; the older
test_donor_read_session.py::test_join_is_bounded_by_the_window_and_discards_a_straggler pins that superseded rule.

Assumptions beyond the contract's names (listed in the falsifier's report):
- accounting() is a mapping with an integer "abandoned_threads" (worker threads still running when close()
  returned); CLOSE_WAIT_S is the module constant linkscope.pipeline.donor_reads.CLOSE_WAIT_S, read when close() runs.
- close() bounds its wait with the deadline's own clock (the fake one): at most min(CLOSE_WAIT_S, remaining) real
  seconds.
- A wave abort either discards the session (no rows) or labels the cut row unavailable:cancelled.
- A session built with reader=None reads with the real dom_reading.read_whole_document and its own parser children.
"""

from __future__ import annotations

import copy
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    Page,
    call_with_timeout,
    dr,
    eligible_donors,
    field,
    fetch_owner,
    new_session,
    offer,
    outcomes,
    plan,
    rows,
    snapshot,
    start_and_bind,
)

C0 = 1000.0
DURATION = 300.0
CLIENT = "client.example"
LATE = "unavailable:donor_window_late"
GRACE_S = 3.0  # real seconds a fixed join()/close() gets to notice the fake clock (its poll step is 0.25 s)
HOLD_S = 30.0  # a straggler is released by the test well before this


class Straggler:
    """Fetch number `which` (0-based, in start order) blocks after its requests until released, ignoring
    should_stop(); every fetch start is recorded with the fake clock's time."""

    def __init__(self, book: Book, which: int = 0) -> None:
        self.release, self.holding, self.which, self.book = threading.Event(), threading.Event(), which, book
        self.started: list[float] = []
        real_enter = book.enter

        def enter(url: str, fetcher: Any) -> Any:
            self.started.append(book.clock())
            return real_enter(url, fetcher)

        book.enter = enter  # type: ignore[method-assign]
        book.on_fetched = self._hold

    def _hold(self, number: int, _fetcher: Any) -> None:
        if number == self.which:
            self.holding.set()
            self.release.wait(HOLD_S)

    def wait_holding(self) -> None:
        assert self.holding.wait(10.0), "the straggling fetch never started"


class Background:
    """A call run in its own thread, so the test can move the fake clock while it waits."""

    def __init__(self, fn: Any, name: str) -> None:
        self.box: dict[str, Any] = {}
        self.done = threading.Event()

        def target() -> None:
            try:
                self.box["value"] = fn()
            except BaseException as error:  # noqa: BLE001 - handed back to the test
                self.box["error"] = error
            finally:
                self.done.set()

        self.thread = threading.Thread(target=target, name=f"test-{name}", daemon=True)
        self.thread.start()

    def value(self) -> Any:
        if "error" in self.box:
            raise self.box["error"]
        return self.box.get("value")


def frozen(result: Any) -> Any:
    return copy.deepcopy([field(result, "status"), rows(result), field(result, "subjects"),
                          field(result, "totals", None), field(result, "stop_at_s", None)])


def raw_of(donors: list[dict[str, Any]]) -> dict[str, Any]:
    return {"client": {"domain": CLIENT, "donors": donors}, "competitors": []}


def admitted(result: Any, donors: list[dict[str, Any]]) -> dict[Any, Any]:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    mapping, _dropped = admitted_page_evidence(result, raw_of(donors))
    return mapping


# ======================================================================================================================
# 11.3 join() returns at stop_at, never later; the late row is donor_window_late and the result is final
# ======================================================================================================================


@pytest.mark.parametrize(("reserve", "stop_at"), [(30.0, C0 + 50 + 90), (200.0, C0 + DURATION - 200)],
                         ids=["R30-S+90-binds", "R200-deadline-minus-R-binds"])
def test_join_returns_at_stop_at_with_a_read_in_flight_and_the_result_is_final(reserve: float,
                                                                               stop_at: float) -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    straggler = Straggler(book, which=1)
    donors = eligible_donors("late", 4)
    run = new_session(book, [CLIENT], reserve_s=reserve, duration=DURATION)
    start_and_bind(run)
    clock.set(C0 + 50)  # S = C0 + 50
    offer(run, 0, donors)
    straggler.wait_holding()
    joining = Background(run.session.join, "join")
    try:
        clock.set(stop_at - 0.5)
        assert not joining.done.wait(1.0), "join() returned before stop_at while a read was in flight"
        clock.set(stop_at)  # exactly stop_at: no slack
        returned = joining.done.wait(GRACE_S)
        if not returned:
            pytest.fail(f"join() still waiting {GRACE_S} s after the deadline clock reached stop_at "
                        f"(stop_at = S + {stop_at - C0 - 50:.0f}); it must return at stop_at, never later")
        result = joining.value()
        before = frozen(result)
        requests_at_join = run.session.accounting()["requests"]
    finally:
        straggler.release.set()
        if not joining.done.is_set():
            clock.set(stop_at + 60)  # let a join that missed the bound end, so nothing hangs
            joining.done.wait(10.0)
    assert field(result, "status") == "complete", field(result, "status")
    assert field(result, "stop_at_s") == pytest.approx(stop_at - C0)
    late = [r for r in rows(result) if field(r, "outcome") == LATE]
    assert len(late) == 1, outcomes(result)
    assert field(late[0], "nodes", []) == [] and field(late[0], "dom_complete", None) is not True
    assert all(at < stop_at for at in straggler.started), straggler.started
    # the straggler now finishes its fetch; nothing it brings changes the returned result
    with book.cond:
        assert book.cond.wait_for(lambda: len(book.finished) >= 2, timeout=10.0), book.finished
    time.sleep(0.3)
    assert frozen(result) == before
    again = call_with_timeout(run.session.join, "join() again")
    assert frozen(again) == before
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    assert len(book.entered) == 2 and all(at < stop_at for at in straggler.started), straggler.started
    assert run.session.accounting()["requests"] == requests_at_join


def test_classification_sees_only_the_timely_rows() -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    straggler = Straggler(book, which=1)
    donors = eligible_donors("cls", 2)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    straggler.wait_holding()
    joining = Background(run.session.join, "join")
    try:
        clock.set(C0 + 90)
        if not joining.done.wait(GRACE_S):
            pytest.fail("join() did not return at stop_at")
        result = joining.value()
    finally:
        straggler.release.set()
        if not joining.done.is_set():
            clock.set(C0 + 200)
            joining.done.wait(10.0)
    with book.cond:
        book.cond.wait_for(lambda: len(book.finished) >= 2, timeout=10.0)
    time.sleep(0.3)
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    by_outcome = {field(r, "outcome"): field(r, "donor_domain") for r in rows(result)}
    assert set(by_outcome) == {"read_whole", LATE}, by_outcome
    mapping = admitted(result, donors)
    assert set(mapping) == {(CLIENT, by_outcome["read_whole"])}, mapping  # the timely row only


def test_no_request_starts_after_stop_at_with_four_workers() -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=4, gated=True)
    straggler = Straggler(book, which=99)  # records start times only
    donors = eligible_donors("four", 12)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    book.wait_entered(4)  # four fetches held at the gate
    joining = Background(run.session.join, "join")
    try:
        clock.set(C0 + 90)
        returned = joining.done.wait(GRACE_S)
    finally:
        book.release(100)
        if not joining.done.is_set():
            clock.set(C0 + 200)
            joining.done.wait(10.0)
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    assert returned, "join() did not return at stop_at"
    assert len(book.entered) == 4 and all(at < C0 + 90 for at in straggler.started), straggler.started
    assert book.sent == 0, "a request was sent after stop_at"  # the held fetches send only after the gate
    assert outcomes(joining.value()).get(LATE) == 4, outcomes(joining.value())


# ======================================================================================================================
# 11.3 close() is bounded and reports abandoned threads
# ======================================================================================================================


def _cancelled_with_a_straggler(clock: FakeClock) -> tuple[Any, Straggler]:
    book = Book(clock, threads=1)
    straggler = Straggler(book, which=0)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, eligible_donors("cl", 2))
    straggler.wait_holding()
    run.session.cancel("collect_failed")
    assert call_with_timeout(run.session.join, "join()") is None
    return run, straggler


def test_close_waits_at_most_close_wait_s_and_counts_the_abandoned_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dr(), "CLOSE_WAIT_S", 1.0)
    run, straggler = _cancelled_with_a_straggler(FakeClock(C0))
    closing = Background(run.session.close, "close")
    try:
        assert closing.done.wait(1.0 + GRACE_S), "close() waited past CLOSE_WAIT_S"
        accounting = run.session.accounting()
    finally:
        straggler.release.set()
        closing.done.wait(40.0)
    assert isinstance(accounting.get("abandoned_threads"), int) and accounting["abandoned_threads"] >= 1, accounting


@pytest.mark.parametrize("remaining", [1.0, 0.0])
def test_close_waits_no_later_than_the_invocation_deadline(remaining: float) -> None:
    clock = FakeClock(C0)
    run, straggler = _cancelled_with_a_straggler(clock)
    clock.set(run.deadline.deadline_at - remaining)  # CLOSE_WAIT_S (30 s) is the later bound here
    closing = Background(run.session.close, "close")
    started = time.monotonic()
    try:
        returned = closing.done.wait(remaining + GRACE_S)
        took = time.monotonic() - started
        accounting = run.session.accounting()
    finally:
        straggler.release.set()
        closing.done.wait(40.0)
    assert returned, f"close() still waiting {remaining + GRACE_S} s with {remaining} s to the invocation deadline"
    assert took <= remaining + GRACE_S
    assert accounting.get("abandoned_threads", 0) >= 1, accounting


def test_close_with_every_thread_ended_reports_none_abandoned() -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=1)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, eligible_donors("ok", 2))
    result = call_with_timeout(run.session.join, "join()")
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    assert outcomes(result) == {"read_whole": 2}, outcomes(result)
    assert run.session.accounting().get("abandoned_threads") == 0, run.session.accounting()


# ======================================================================================================================
# 11.3 the session's own parser children are killed at stop_at (real child, no network)
# ======================================================================================================================

EVIDENCE = (Path(__file__).resolve().parents[1] / "linkscope" / "pagereads" / "evidence.py").resolve()
SLOW_DOC = (b"<!DOCTYPE html><html><head><meta charset=utf-8></head><body>"
            + "".join("<b class=a{0}><i class=b{0}><u class=c{0}>t".format(i) for i in range(4000)).encode()
            + b"</body></html>")  # html5lib needs > 10 s for it


def _parser_children() -> set[int]:
    me = os.getpid()
    prefix = [os.fsencode(sys.executable), b"-I", os.fsencode(str(EVIDENCE)), b"--worker"]
    found = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text(encoding="ascii", errors="replace").rsplit(")", 1)[1].split()
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if int(fields[1]) == me and fields[0] != "Z" and argv[:len(prefix)] == prefix:
                found.add(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue
    return found


def test_the_sessions_own_parser_is_killed_at_stop_at() -> None:
    from linkscope.pipeline.deadline import RunDeadline

    clock = FakeClock(C0)
    book = Book(clock, threads=1, default_body=SLOW_DOC)
    deadline = RunDeadline(duration=DURATION, clock=clock)
    session = dr().DonorReadSession(plan().POLICY, deadline=deadline, reserve_s=30.0, approved_subjects=[CLIENT],
                                    fetcher_factory=book.fetcher_factory, reader=None,
                                    executor_factory=book.executor_factory, clock=clock)
    known = _parser_children()
    session.start()
    bound = session.bind_wave([CLIENT], threading.Event())
    assert bound is not None
    bound(0, CLIENT, snapshot(eligible_donors("parse", 1)))
    ends, child = time.monotonic() + 15.0, None
    while child is None and time.monotonic() < ends:
        child = next(iter(_parser_children() - known), None)
        time.sleep(0.02)
    assert child is not None, "the parser child never started"
    joining = Background(session.join, "join")
    try:
        clock.set(C0 + 90)  # stop_at
        ends = time.monotonic() + GRACE_S
        while child in _parser_children() and time.monotonic() < ends:
            time.sleep(0.02)
        killed = child not in _parser_children()
    finally:
        clock.set(C0 + 200)
        joining.done.wait(15.0)
        session.cancel("test_teardown")
        call_with_timeout(session.close, "close()", timeout=40.0)
        if child in _parser_children():
            os.kill(child, signal.SIGKILL)  # test cleanup
    assert killed, "the session's own parser was still running after stop_at"
    result = joining.value()
    if result is not None:
        assert [field(r, "outcome") for r in rows(result)] == [LATE], outcomes(result)


# ======================================================================================================================
# 11.4 honest labels for a fetch cut (DeadlineReached)
# ======================================================================================================================


def _settled(book: Book, count: int) -> None:
    """Wait until `count` fetches have ended (returned or raised), then let the session record them."""
    with book.cond:
        assert book.cond.wait_for(lambda: book.ended >= count, timeout=10.0), book.ended  # type: ignore[attr-defined]
    time.sleep(0.3)


def _counting(book: Book) -> Book:
    book.ended = 0  # type: ignore[attr-defined]
    real = book.fetcher_factory

    def factory(*args: Any, **kwargs: Any) -> Any:
        fetcher = real(*args, **kwargs)
        fetch_page = fetcher.fetch_page

        def counted(url: str, chain: Any = None) -> Any:
            try:
                return fetch_page(url, chain)
            finally:
                with book.cond:
                    book.ended += 1  # type: ignore[attr-defined]
                    book.cond.notify_all()

        fetcher.fetch_page = counted
        return fetcher

    book.fetcher_factory = factory  # type: ignore[method-assign]
    return book


def test_a_cut_by_the_donor_window_while_global_time_remains_is_donor_window() -> None:
    clock = FakeClock(C0)
    book = _counting(Book(clock, threads=1))
    book.default = Page(duration=500.0)  # outlasts left(): the fake advances to stop_at and raises DeadlineReached
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, eligible_donors("dw", 3))
    _settled(book, 1)
    assert run.deadline.remaining() > 0  # the invocation has time left: only the donor window ended
    result = call_with_timeout(run.session.join, "join()")
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    labels = [field(r, "outcome") for r in rows(result) if field(r, "attempted", True)
              and not str(field(r, "outcome")).startswith("not_attempted:")]
    assert labels == ["unavailable:donor_window"], outcomes(result)


def test_a_cut_by_the_wave_abort_is_cancelled_never_run_deadline() -> None:
    clock = FakeClock(C0)
    book = _counting(Book(clock, threads=1, gated=True))
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, eligible_donors("ab", 3))
    book.wait_entered(1)
    run.abort.set()
    book.release(100)
    _settled(book, 1)
    result = call_with_timeout(run.session.join, "join()")
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    if result is None or str(field(result, "status")).startswith("discarded:"):
        assert result is None or rows(result) == []
        return
    cut = [field(r, "outcome") for r in rows(result) if str(field(r, "outcome")).startswith("unavailable:")]
    assert cut == ["unavailable:cancelled"], outcomes(result)


def test_a_cut_after_the_global_deadline_is_run_deadline() -> None:
    clock = FakeClock(C0)
    book = _counting(Book(clock, threads=1))
    donors = eligible_donors("rd", 3)
    holder: list[Any] = []

    def expire(number: int, _fetcher: Any) -> None:
        if number == 0:
            deadline = holder[0].deadline
            clock.advance(5.0)
            deadline.duration = clock() - deadline.started_at - 1.0  # the invocation deadline has passed

    book.on_fetched = expire
    book.default = Page(raises=fetch_owner().DeadlineReached())
    run = new_session(book, [CLIENT], reserve_s=30.0)
    holder.append(run)
    start_and_bind(run)
    offer(run, 0, donors)
    _settled(book, 1)
    result = call_with_timeout(run.session.join, "join()")
    call_with_timeout(run.session.close, "close()", timeout=40.0)
    cut = [field(r, "outcome") for r in rows(result) if str(field(r, "outcome")).startswith("unavailable:")]
    assert cut == ["unavailable:run_deadline"], outcomes(result)
    assert not [r for r in rows(result) if field(r, "outcome") == LATE]
