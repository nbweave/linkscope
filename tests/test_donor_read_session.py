# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 v2, section 5.1-5.2 (DonorReadSession in
linkscope/pipeline/donor_reads.py) and the section 9 bullets "Caps and clock" (except the full-report overlap run) and
"Guard" for the session.

Written from the contract text before the code exists. Fake clock (RunDeadline on it), fake fetcher factory, a
template reader and a recording executor (tests/donor_read_session_fakes.py); no socket, no file, every wait
bounded. The executor has one thread unless a test says otherwise, so every pick sequence is deterministic.

Assumptions beyond the contract's names are listed in donor_read_session_fakes' docstring, plus:
- S is RunDeadline's local start "donor_read" (deadline.start_local("donor_read")), read from its _local_started;
- when the run's global deadline has passed, a row not yet started is not_attempted:run_deadline (the more
  specific code wins over donor_budget);
- a cancelled session's join() returns None; a session discarded at bind (subject_set_mismatch) returns None or a
  result whose status is "discarded:subject_set_mismatch" with no rows;
- the session's FetchLimits carry the section 4 values in content_fetch.FetchLimits' fields.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from tests.donor_read_session_fakes import (
    BYTE_LEDGER,
    PAGE_BYTES,
    PIPELINE_PROBE,
    REQUEST_CAP,
    ROBOTS_BYTES,
    SUBJECT_PROBE,
    Book,
    FakeClock,
    Page,
    WriteSpy,
    call_with_timeout,
    close,
    dispatched,
    eligible_donors,
    field,
    fetch_owner,
    html,
    join,
    new_session,
    offer,
    outcomes,
    read_count,
    rows,
    run_wave,
    snapshot,
    start_and_bind,
)
from tests.offline_ahrefs import SocketBlockedError

C0 = 1000.0
DURATION = 300.0
CLIENT, RIVAL, OTHER = "client.example", "rival.example", "third.example"


def one_subject(count: int = 12, prefix: str = "w") -> list[tuple[str, list[dict[str, Any]]]]:
    return [(CLIENT, eligible_donors(prefix, count))]


def local_start(run: Any) -> float | None:
    return run.deadline._local_started.get("donor_read")


# ======================================================================================================================
# start(), S, threads and contexts
# ======================================================================================================================


def test_start_creates_no_thread_and_no_fetcher() -> None:
    book = Book(FakeClock(C0))
    run = new_session(book, [CLIENT])
    before = set(threading.enumerate())
    run.session.start()
    assert set(threading.enumerate()) == before
    assert book.fetchers == [] and book.submits == []
    assert local_start(run) is None
    run.session.cancel("test_over")
    assert call_with_timeout(run.session.join, "join()") is None
    close(run)


def test_s_is_the_first_dispatch_and_is_never_reset() -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    run = new_session(book, [CLIENT, RIVAL, OTHER])
    start_and_bind(run)
    clock.set(C0 + 3)
    offer(run, 0, [])  # nothing to dispatch: S is not set
    assert local_start(run) is None
    clock.set(C0 + 7)
    offer(run, 1, eligible_donors("a", 3))
    book.wait_entered(3)
    clock.set(C0 + 40)
    offer(run, 2, eligible_donors("b", 3))
    result = join(run)
    close(run)
    assert local_start(run) == C0 + 7
    assert read_count(outcomes(result)) == 6


def test_session_threads_see_the_start_context_and_never_the_subject_workers() -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    run = new_session(book, [CLIENT, RIVAL])
    token = PIPELINE_PROBE.set("pipeline")
    try:
        start_and_bind(run)
    finally:
        PIPELINE_PROBE.reset(token)

    def subject_worker(j: int, prefix: str) -> None:
        SUBJECT_PROBE.set(f"subject-{j}")
        offer(run, j, eligible_donors(prefix, 4))

    for j, prefix in ((0, "c"), (1, "r")):
        call_with_timeout(lambda j=j, prefix=prefix: subject_worker(j, prefix), f"subject {j}")
    result = join(run)
    close(run)
    assert read_count(outcomes(result)) == 8
    assert book.probes and all(seen == (None, "pipeline") for seen in book.probes), book.probes


def test_fetchers_get_the_policy_limits_one_ledger_and_left() -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    seen: list[tuple[float, bool]] = []
    book.on_fetched = lambda number, fetcher: seen.append((fetcher.deadline_remaining(), fetcher.should_stop()))
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    clock.set(C0 + 20)
    offer(run, 0, eligible_donors("l", 2))
    result = join(run)
    close(run)
    assert read_count(outcomes(result)) == 2
    limits = book.factory_calls[0][1][0] if book.factory_calls[0][1] else book.factory_calls[0][2]["limits"]
    assert isinstance(limits, fetch_owner().FetchLimits)
    assert (limits.max_requests, limits.connect_timeout_s, limits.read_gap_s, limits.total_s, limits.dns_timeout_s,
            limits.per_host_interval_s, limits.max_page_hops, limits.max_robots_hops, limits.max_body_bytes,
            limits.max_robots_bytes) == (REQUEST_CAP, 5, 5, 12, 3, 5, 3, 5, PAGE_BYTES, ROBOTS_BYTES)
    ledgers = {id(f.body_ledger) for f in book.fetchers}
    assert len(ledgers) == 1 and book.fetchers[0].body_ledger is not None
    assert book.fetchers[0].body_ledger.total == BYTE_LEDGER
    # S = C0 + 20; stop_at = min(S + 90, deadline_at - 30) = C0 + 110; left = 90 at the fetch, nothing stops it
    assert seen == [(pytest.approx(90.0), False), (pytest.approx(90.0), False)]


# ======================================================================================================================
# The window: stop_at, run_reserve, donor_budget, classify start
# ======================================================================================================================


@pytest.mark.parametrize(("reserve", "s_offset", "read", "stop_at"), [
    (30, 50, 22, C0 + 140),    # S + 90 binds: picks every 4 s while left >= 3, the last at left 6
    (30, 200, 17, C0 + 270),   # deadline_at - R binds (70 s)
    (200, 50, 12, C0 + 100),   # deadline_at - R binds (50 s)
])
def test_stop_at_is_the_nearer_of_s_plus_90_and_deadline_minus_r(reserve: float, s_offset: float, read: int,
                                                                   stop_at: float) -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    book.default = Page(duration=4.0)  # every read ends with at least 2 s left, so no parse is refused
    run = new_session(book, [CLIENT, RIVAL], reserve_s=reserve)
    start_and_bind(run)
    clock.set(C0 + s_offset)
    offer(run, 0, eligible_donors("t", 12))
    offer(run, 1, eligible_donors("u", 12))
    result = join(run)
    close(run)
    counts = outcomes(result)
    assert read_count(counts) == read, counts
    assert counts.get("not_attempted:donor_budget", 0) == 24 - read, counts
    assert local_start(run) == C0 + s_offset
    # classify can start no later than stop_at: the window never runs past it
    assert clock() <= stop_at + 1e-9
    assert clock() <= C0 + DURATION - reserve + 1e-9


@pytest.mark.parametrize(("step", "read", "cut", "budget"), [(29.0, 3, 1, 8), (29.5, 3, 0, 9)])
def test_a_pick_with_less_than_3_s_left_is_donor_budget(step: float, read: int, cut: int, budget: int) -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    book.default = Page(duration=step)
    result, run = run_wave(book, one_subject())
    counts = outcomes(result)
    assert read_count(counts) == read, counts
    assert counts.get("not_attempted:donor_budget", 0) == budget, counts
    assert sum(counts.values()) - read - budget == cut, counts  # left exactly 3 at S+87: dispatched, then cut


@pytest.mark.parametrize("reserve", [30.0, 200.0])
@pytest.mark.parametrize(("margin", "reserved"), [(10.0, False), (9.999, True)])
def test_no_window_left_at_the_first_offer_is_run_reserve(reserve: float, margin: float, reserved: bool) -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    run = new_session(book, [CLIENT], reserve_s=reserve)
    start_and_bind(run)
    clock.set(C0 + DURATION - reserve - margin)
    before = set(threading.enumerate())
    offer(run, 0, eligible_donors("v", 5))
    if reserved:
        assert set(threading.enumerate()) == before  # no thread starts
    result = join(run)
    close(run)
    counts = outcomes(result)
    if reserved:
        assert counts == {"not_attempted:run_reserve": 5}, counts
        assert book.entered == [] and book.submits == []
    else:
        assert read_count(counts) == 5, counts


def test_the_run_deadline_passed_is_not_attempted_and_a_fetch_cut_by_it_unavailable() -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    subjects = one_subject(6, "g")
    cut = subjects[0][1][2]
    holder: list[Any] = []

    def expire(number: int, fetcher: Any) -> None:
        if book.entered[number] == cut["url_from"]:
            deadline = holder[0].deadline
            deadline.duration = clock() - deadline.started_at  # the persisted expiry clipped the run (constrain)

    book.on_fetched = expire
    book.pages[cut["url_from"]] = Page(raises=fetch_owner().DeadlineReached())
    run = new_session(book, [CLIENT])
    holder.append(run)
    start_and_bind(run)
    offer(run, 0, subjects[0][1])
    result = join(run)
    close(run)
    counts = outcomes(result)
    mine = [r for r in rows(result) if field(r, "donor_domain") == cut["root_name_source"]]
    assert [field(r, "outcome") for r in mine] == ["unavailable:run_deadline"]
    started = len(book.entered)
    assert book.entered[-1] == cut["url_from"]
    assert read_count(counts) == started - 1, counts
    assert counts.get("not_attempted:run_deadline", 0) == 6 - started, counts


# ======================================================================================================================
# Ceilings: bytes (the request, row, subject and host ceilings are in test_donor_read_plan.py)
# ======================================================================================================================


@pytest.mark.parametrize(("delta", "refused"), [(-1, 0), (0, 0), (1, 1)])
def test_the_byte_ledger_refuses_a_body_it_cannot_cover(delta: int, refused: int) -> None:
    subjects = [(CLIENT, eligible_donors("x", 12)), (RIVAL, eligible_donors("y", 12)), (OTHER, eligible_donors("z", 2))]
    first = html("<p>" + "a" * (331_647 + delta - len(html("<p></p>"))) + "</p>")
    assert len(first) == 331_647 + delta
    full, small = b"x" * PAGE_BYTES, html("<p>small</p>")
    book = Book(FakeClock(C0))
    book.body_for_call = lambda number: first if number == 0 else (full if number <= 24 else small)
    result, _run = run_wave(book, subjects)
    counts = outcomes(result)
    assert len(book.entered) == 26
    assert counts.get("unavailable:byte_ceiling", 0) == refused, counts
    ledger = book.fetchers[0].body_ledger
    assert ledger.charged <= BYTE_LEDGER


# ======================================================================================================================
# Least-served pick with arrivals at 0, 30 and 60 s
# ======================================================================================================================


def _expected_picks(arrivals: list[tuple[int, int]], sizes: list[int], total: int) -> list[int]:
    """The subject of each pick: arrivals[i] = (picks made before subject j arrives, j); least served first, ties to
    the smallest j; before the last arrival q_j = min(|E_j|, b_j), after it the final q (reference planner)."""
    from tests.donor_read_session_fakes import ref_quotas, ref_reservations

    n = len(sizes)
    b, final = ref_reservations(n), ref_quotas(sizes)
    arrived: list[int] = []
    served = [0] * n
    picks: list[int] = []
    pending = sorted(arrivals)
    while len(picks) < total:
        while pending and pending[0][0] <= len(picks):
            arrived.append(pending.pop(0)[1])
        quota = final if len(arrived) == n else [min(s, bj) for s, bj in zip(sizes, b)]
        ready = [j for j in arrived if served[j] < quota[j]]
        if not ready:
            raise AssertionError("the schedule leaves the worker idle")
        j = min(ready, key=lambda k: (served[k], k))
        served[j] += 1
        picks.append(j)
    return picks


def test_least_served_catch_up_with_arrivals_at_0_30_and_60_s() -> None:
    clock = FakeClock(C0)
    book = Book(clock, gated=True)
    domains = [CLIENT, RIVAL, OTHER]
    donors = [eligible_donors(f"ls{j}", 12) for j in range(3)]
    subject_of = {d["url_from"]: j for j, rows_j in enumerate(donors) for d in rows_j}
    run = new_session(book, domains)
    start_and_bind(run)
    offer(run, 0, donors[0])  # t = 0
    book.wait_entered(1)
    book.release(4)
    book.wait_entered(5)  # 4 done, the 5th picked and waiting
    clock.set(C0 + 30)
    offer(run, 1, donors[1])
    book.release(10)
    book.wait_entered(15)
    clock.set(C0 + 60)
    offer(run, 2, donors[2])
    book.release(100)
    result = join(run)
    close(run)
    got = [subject_of[url] for url in book.entered]
    assert got == _expected_picks([(0, 0), (5, 1), (15, 2)], [12, 12, 12], 36)
    assert got[5:10] == [1] * 5  # catch-up: the late subject first
    assert local_start(run) == C0
    assert [dispatched(result, d) for d in domains] == [12, 12, 12]


# ======================================================================================================================
# Cancel, abort, subject set
# ======================================================================================================================


def test_cancel_stops_new_work_join_returns_nothing_and_nothing_is_written(monkeypatch: pytest.MonkeyPatch,
                                                                           tmp_path: Any) -> None:
    monkeypatch.chdir(tmp_path)
    clock = FakeClock(C0)
    book = Book(clock, gated=True)
    run = new_session(book, [CLIENT, RIVAL])
    spy = WriteSpy(monkeypatch)
    start_and_bind(run)
    offer(run, 0, eligible_donors("k", 12))
    book.wait_entered(1)
    book.release(2)
    book.wait_entered(3)
    run.session.cancel("collect_failed")
    assert book.fetchers and all(f.should_stop is not None and f.should_stop() is True for f in book.fetchers)
    offer(run, 1, eligible_donors("k2", 12))
    book.release(100)
    assert join(run) is None
    close(run)
    assert len(book.entered) == 3
    assert spy.writes == [] and list(tmp_path.iterdir()) == []


def test_a_wave_abort_stops_every_fetcher_and_new_work() -> None:
    clock = FakeClock(C0)
    book = Book(clock, gated=True)
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, eligible_donors("ab", 12))
    book.wait_entered(1)
    book.release(1)
    book.wait_entered(2)
    run.abort.set()
    assert all(f.should_stop is not None and f.should_stop() is True for f in book.fetchers)
    book.release(100)
    call_with_timeout(run.session.join, "join()")
    close(run)
    assert len(book.entered) == 2


@pytest.mark.parametrize("bound", [[RIVAL, CLIENT], [CLIENT], [CLIENT, RIVAL, OTHER]])
def test_a_wave_of_other_subjects_dispatches_nothing(bound: list[str]) -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    run = new_session(book, [CLIENT, RIVAL])
    run.session.start()
    offer_fn = run.session.bind_wave(bound, run.abort)
    if offer_fn is not None:
        for j, domain in enumerate(bound):
            offer_fn(j, domain, snapshot(eligible_donors(f"m{j}", 3)))
    result = call_with_timeout(run.session.join, "join()")
    close(run)
    assert book.entered == [] and book.fetchers == [] and book.submits == []
    if result is not None:
        assert field(result, "status") == "discarded:subject_set_mismatch"
        assert list(field(result, "rows")) == []


# ======================================================================================================================
# Guard: a denial is never a row outcome
# ======================================================================================================================


@pytest.mark.parametrize("make", [lambda: NetworkGuardDenied("Offline test guard blocked socket.connect"),
                                  SocketBlockedError], ids=["network_guard", "socket_block"])
def test_a_guard_denial_in_a_read_is_raised_by_join(make: Any) -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    subjects = one_subject(4, "gd")
    denial = make()
    book.pages[subjects[0][1][1]["url_from"]] = Page(raises=denial)
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, subjects[0][1])
    with pytest.raises((NetworkGuardDenied, SocketBlockedError)) as raised:
        join(run)
    close(run)
    assert raised.value is denial or isinstance(raised.value, NetworkGuardDenied)


def test_a_guard_denial_is_raised_even_when_every_other_row_succeeds_with_four_workers() -> None:
    clock = FakeClock(C0)
    book = Book(clock, threads=4)
    subjects = one_subject(12, "g4")
    denial = NetworkGuardDenied("Offline test guard blocked socket.getaddrinfo")
    book.pages[subjects[0][1][7]["url_from"]] = Page(raises=denial)
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, subjects[0][1])
    with pytest.raises(NetworkGuardDenied) as raised:
        join(run)
    close(run)
    assert raised.value is denial


def test_four_real_workers_reach_the_same_counts() -> None:
    subjects = [(CLIENT, eligible_donors("f1", 13)), (RIVAL, eligible_donors("f2", 5))]
    book = Book(FakeClock(C0), threads=4)
    result, _run = run_wave(book, subjects)
    assert [dispatched(result, CLIENT), dispatched(result, RIVAL)] == [12, 5]
    assert book.sent == 2 * 17


# ======================================================================================================================
# Amendment to 5.2 (coordinator): an unexpected exception in a read discards the session; a guard denial still wins
# ======================================================================================================================


def _accounting(run: Any) -> Mapping[str, Any]:
    accounting = run.session.accounting()
    assert {"requests", "bytes"} <= set(accounting), accounting
    return accounting


def _discarded_for(result: Any, name: str) -> None:
    assert result is not None
    assert field(result, "status") == f"discarded:read_error:{name}"
    used = [r for r in field(result, "rows") or [] if str(field(r, "outcome", "")).startswith("read_")]
    assert used == [], used  # no row is left for classification
    assert not [r for r in field(result, "rows") or [] if name in str(field(r, "outcome", ""))]


def test_a_reader_bug_on_one_row_discards_the_session_without_failing_the_run() -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    calls = {"n": 0}
    real_reader = book.reader

    def reader(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("a reader bug")
        return real_reader(*args, **kwargs)

    book.reader = reader  # type: ignore[method-assign]
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, eligible_donors("rv", 4))
    result = join(run)
    accounting = _accounting(run)
    close(run)
    _discarded_for(result, "ValueError")
    assert calls["n"] >= 2
    assert accounting["requests"] == book.sent > 0


def test_a_fetcher_bug_discards_the_session_without_failing_the_run() -> None:
    clock = FakeClock(C0)
    book = Book(clock)
    subjects = one_subject(4, "rt")
    book.pages[subjects[0][1][1]["url_from"]] = Page(raises=RuntimeError("a fetcher bug"))
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, subjects[0][1])
    result = join(run)
    accounting = _accounting(run)
    close(run)
    _discarded_for(result, "RuntimeError")
    assert accounting["requests"] == book.sent > 0


class _OrderedFailures:
    """Two rows that both fail, in a fixed order: one meets the guard while in flight (whatever should_stop() says),
    the other raises ValueError; the second waits until the first has raised."""

    def __init__(self, first: str) -> None:
        self.first = first
        self.lock = threading.Lock()
        self.started: set[str] = set()
        self.both = threading.Event()
        self.raised = threading.Event()
        self.denial = NetworkGuardDenied("Offline test guard blocked socket.connect")
        self.urls: dict[str, str] = {}

    def factory(self, *args: Any, **kwargs: Any) -> Any:
        fetcher = _OrderedFetcher(self)
        for name in ("budget", "should_stop", "deadline_remaining", "body_ledger"):
            if name in kwargs:
                setattr(fetcher, name, kwargs[name])
        return fetcher


class _OrderedFetcher:
    def __init__(self, plan: _OrderedFailures) -> None:
        self.plan = plan
        self.budget: Any = None
        self.should_stop: Any = None
        self.deadline_remaining: Any = None
        self.body_ledger: Any = None

    def fetch_page(self, url: str, chain: Any = None) -> dict[str, Any]:
        import time

        plan = self.plan
        kind = plan.urls[url]
        with plan.lock:
            plan.started.add(kind)
            if len(plan.started) == 2:
                plan.both.set()
        assert plan.both.wait(WAIT_S_REAL), "both reads must be in flight"
        if kind != plan.first:
            assert plan.raised.wait(WAIT_S_REAL)
            time.sleep(0.05)  # the session handles the first failure before the second happens
        try:
            if kind == "denial":
                raise plan.denial
            raise ValueError("a fake's bug")
        finally:
            plan.raised.set()


@pytest.mark.parametrize("first", ["error", "denial"])
def test_a_guard_denial_takes_precedence_over_a_read_error(first: str) -> None:
    plan = _OrderedFailures(first)
    book = Book(FakeClock(C0), threads=4)
    donors = eligible_donors("pr", 2)
    plan.urls = {donors[0]["url_from"]: "denial", donors[1]["url_from"]: "error"}
    book.fetcher_factory = plan.factory  # type: ignore[method-assign]
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, donors)
    with pytest.raises(NetworkGuardDenied) as raised:
        join(run)
    close(run)
    assert raised.value is plan.denial
    assert plan.started == {"denial", "error"}


# ======================================================================================================================
# Review gaps (coordinator, clarifying 5.2): (F) join() is bounded by the window on the deadline's clock (contract
# 11.3: at stop_at, no slack; a straggler is donor_window_late and the result is final);
# (G) after a non-guard read error every fetcher stops, and a guard denial met in flight still wins
# ======================================================================================================================


def test_join_returns_at_stop_at_and_a_straggler_is_donor_window_late() -> None:
    import copy
    import time

    clock = FakeClock(C0)
    book = Book(clock)
    release, at_stop = threading.Event(), threading.Event()
    stop_at = C0 + 90.0  # S = C0, R = 30: min(S + 90, deadline_at - R) = C0 + 90

    def straggle(number: int, fetcher: Any) -> None:
        """Fetch 1 ignores left(): the fake clock runs on (0.5 s per 20 ms real) up to exactly stop_at, then the
        read stays in flight until released (bounded)."""
        if number != 1:
            return
        ends = time.monotonic() + 15.0
        while clock() < stop_at and time.monotonic() < ends:
            clock.advance(min(0.5, stop_at - clock()))
            release.wait(0.02)
        at_stop.set()
        release.wait(max(0.0, ends - time.monotonic()))

    book.on_fetched = straggle
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, eligible_donors("jt", 3))
    box: dict[str, Any] = {}
    joining = threading.Thread(target=lambda: box.setdefault("out", (run.session.join(), clock())), daemon=True)
    joining.start()
    try:
        assert at_stop.wait(10.0), "the straggler never brought the clock to stop_at"
        joining.join(5.0)  # real seconds for join() to notice the deadline clock at stop_at
        returned = not joining.is_alive()
    finally:
        if joining.is_alive():
            clock.set(stop_at + 60.0)  # unblock a join() that missed the bound, so nothing hangs
            joining.join(10.0)
    if not returned:
        release.set()
        close(run)
        pytest.fail("join() still waiting 5 s after the deadline clock reached stop_at (no slack allowed)")
    result, returned_at = box["out"]
    before = copy.deepcopy([field(result, "status"), field(result, "rows"), field(result, "subjects")])
    release.set()  # the straggler now finishes its fetch and its read
    with book.cond:
        assert book.cond.wait_for(lambda: len(book.finished) >= 2, timeout=10.0), book.finished
    time.sleep(0.3)
    after = copy.deepcopy([field(result, "status"), field(result, "rows"), field(result, "subjects")])
    close(run)
    assert returned_at == stop_at, returned_at - stop_at
    assert field(result, "status") == "complete", field(result, "status")
    by_order = [field(r, "outcome") for r in field(result, "rows")]
    assert by_order[0] == "read_whole" and by_order[1] == "unavailable:donor_window_late", by_order
    assert all(o.startswith("not_attempted:") for o in by_order[2:]), by_order
    assert after == before
    assert all(f.should_stop is not None and f.should_stop() is True for f in book.fetchers)


class _StepFetcher:
    """A fake fetcher whose two rows interleave: row A fails once row B has sent its first request; B then sends two
    more requests only if should_stop() stays False (or, with `deny`, meets the guard once it is told to stop)."""

    def __init__(self, shared: dict[str, Any], limits: Any) -> None:
        self.shared, self.limits = shared, limits
        self.budget: Any = None
        self.should_stop: Any = None
        self.deadline_remaining: Any = None
        self.body_ledger: Any = None

    def _send(self, url: str) -> None:
        if self.should_stop is not None and self.should_stop():
            raise fetch_owner().DeadlineReached
        if self.budget is not None:
            self.budget.take()
        with self.shared["lock"]:
            self.shared["sent"].append(url)

    def fetch_page(self, url: str, chain: Any = None) -> dict[str, Any]:
        import time

        shared = self.shared
        if url == shared["a"]:
            self._send(url)
            assert shared["b_started"].wait(WAIT_S_REAL), "row B never started"
            raise RuntimeError("a fetcher bug")
        self._send(url)
        shared["b_started"].set()
        ends = time.monotonic() + 2.0  # time for the session to handle A's error
        while time.monotonic() < ends and not (self.should_stop is not None and self.should_stop()):
            time.sleep(0.01)
        if shared["deny"] is not None and self.should_stop is not None and self.should_stop():
            raise shared["deny"]
        for _ in range(2):
            self._send(url)
        return {"outcome": "fetched", "hops": 0, "final_url": url, "charset": None,
                "body": html("<p>b</p>")}


WAIT_S_REAL = 10.0


def _step_run(deny: BaseException | None) -> tuple[Any, dict[str, Any], list[_StepFetcher]]:
    clock = FakeClock(C0)
    book = Book(clock, threads=4)
    donors = eligible_donors("st", 2)
    shared: dict[str, Any] = {"a": donors[0]["url_from"], "b": donors[1]["url_from"], "lock": threading.Lock(),
                              "sent": [], "b_started": threading.Event(), "deny": deny}
    made: list[_StepFetcher] = []

    def factory(*args: Any, **kwargs: Any) -> _StepFetcher:
        fetcher = _StepFetcher(shared, args[0] if args else kwargs.get("limits"))
        for name in ("budget", "should_stop", "deadline_remaining", "body_ledger"):
            if name in kwargs:
                setattr(fetcher, name, kwargs[name])
        made.append(fetcher)
        return fetcher

    book.fetcher_factory = factory  # type: ignore[method-assign]
    run = new_session(book, [CLIENT])
    start_and_bind(run)
    offer(run, 0, donors)
    return run, shared, made


def test_after_a_read_error_every_fetcher_stops_and_no_further_request_starts() -> None:
    run, shared, made = _step_run(None)
    result = join(run)
    close(run)
    assert field(result, "status") == "discarded:read_error:RuntimeError"
    assert shared["sent"].count(shared["b"]) == 1, shared["sent"]  # B sent nothing after A's error
    assert made and all(f.should_stop is not None and f.should_stop() is True for f in made)


def test_a_guard_denial_met_by_an_in_flight_read_after_a_read_error_is_still_raised() -> None:
    denial = NetworkGuardDenied("Offline test guard blocked socket.connect")
    run, shared, _made = _step_run(denial)
    with pytest.raises(NetworkGuardDenied) as raised:
        join(run)
    close(run)
    assert raised.value is denial
    assert shared["sent"].count(shared["b"]) == 1
