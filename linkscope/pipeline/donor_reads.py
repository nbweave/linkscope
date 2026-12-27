# -*- coding: utf-8 -*-
"""The live donor-read session (contract LIVE-DONOR-READS-20261004 v2, sections 5.1-5.4).

One session per run: start() in the pipeline thread captures the context (no thread, no fetcher); bind_wave() takes
the approved subjects of the one subject wave; offer() receives each subject's donor snapshot from its worker and
dispatches through the planner (linkscope.pipeline.donor_read_plan); join() waits for the window or the work to end and
returns a DonorReadResult; close() is bounded. Every thread runs in a copy of the context captured at start(), never
a subject worker's. The session writes no file: donor-reads.json is written by linkscope.pipeline.donor_reads_record.

The window: S is the first dispatch (deadline.start_local("donor_read")); stop_at = min(S + 90, deadline_at - R),
recomputed at every pick; left() = min(deadline.remaining(local "donor_read", 90), stop_at - now). A
NetworkGuardDenied in any read is never a row outcome: join() re-raises it. Any other exception in a read discards
the whole session (discarded:read_error:<type>); join() then raises nothing.
"""

from __future__ import annotations

import contextvars
import hashlib
import inspect
import json
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pagereads import dom_reading
from linkscope.pagereads import fetch as page_fetch
from linkscope.pagereads.evidence import exact_key
from linkscope.pagereads.fetch import (
    BudgetExhausted,
    ByteLedger,
    DeadlineReached,
    Fetcher,
    FetchLimits,
    RobotsCache,
    SharedBudgetView,
    SharedRequestBudget,
)
from linkscope.pagereads.reading_context import context_sha256, reading_context
from linkscope.pipeline.donor_read_plan import POLICY, Candidate, Selection, policy_sha256, sample_sha256

__all__ = ["POLICY", "DonorReadResult", "DonorReadSession", "default_executor_factory", "default_fetcher_factory",
           "fetch_limits", "policy_sha256"]

LOCAL_NAME = "donor_read"
WAIT_STEP_S = 0.25
CLOSE_WAIT_S = 30.0  # close(): at most this, and never past the invocation deadline (contract 11.3)
LATE = "unavailable:donor_window_late"  # a row still unfinished at stop_at (contract 11.3)
MISMATCH = "unavailable:reading_mismatch"  # a reading not bound to this row's own fetched bytes (contract 11.6)
# a fetch cut already says why it did not finish (contract 11.4); only a result is late at commit (12.4)
CUT_LABELS = frozenset({"unavailable:donor_window", "unavailable:run_deadline", "unavailable:cancelled"})
ADMITTED_VERDICTS = frozenset({"admitted:whole", "admitted:partial"})
SCOPES = frozenset({"whole", "partial", None})
# fetch_page outcomes that are a ceiling, not the site's answer (a deadline cut is labelled by _cut_label, 11.4)
_FETCH_OUTCOMES = {"body_budget_exhausted": "byte_ceiling", "robots_budget_exhausted": "byte_ceiling"}


@dataclass(frozen=True)
class DonorReadResult:
    """What one session read. rows: one dict per selected row (host-cap rows included), in pick order; subjects: per
    subject in j order; snapshots[j]: (domain, the canonical JSON rows offered) or None; arrivals: j in arrival
    order; window_start_s / stop_at_s are seconds from the run's start (None without a dispatch)."""

    status: str
    policy_id: str
    policy_sha256: str
    sample_sha256: str | None
    rows: list[dict[str, Any]]
    subjects: list[dict[str, Any]]
    arrivals: list[int]
    snapshots: list[tuple[str, tuple[str, ...]] | None]
    totals: dict[str, Any]
    window_start_s: float | None
    stop_at_s: float | None
    reserve_s: float


def fetch_limits(policy: Mapping[str, Any]) -> FetchLimits:
    return FetchLimits(
        max_requests=int(policy["max_requests"]), connect_timeout_s=float(policy["connect_timeout_s"]),
        read_gap_s=float(policy["read_gap_s"]), total_s=float(policy["page_total_s"]),
        max_body_bytes=int(policy["max_body_bytes"]), max_robots_bytes=int(policy["max_robots_bytes"]),
        max_page_hops=int(policy["max_page_hops"]), max_robots_hops=int(policy["max_robots_hops"]),
        per_host_interval_s=float(policy["per_host_interval_s"]), dns_timeout_s=float(policy["dns_timeout_s"]))


def default_fetcher_factory(limits: FetchLimits, *, should_stop: Callable[[], bool] | None = None,
                            deadline_remaining: Callable[[], float] | None = None) -> Fetcher:
    return Fetcher(limits, should_stop=should_stop, deadline_remaining=deadline_remaining)


def default_executor_factory(max_workers: int) -> Executor:
    return ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="donor-read")


def _fetch_outcome(fetched: Mapping[str, Any]) -> str:
    outcome = str(fetched.get("outcome"))
    if outcome == "fetched":
        return outcome
    return f"unavailable:{_FETCH_OUTCOMES.get(outcome, outcome)}"


def _bound_node(node: Mapping[str, Any], capture: str, subject: str) -> bool:
    preorder = node.get("preorder")
    verdict = node.get("verdict")
    return (isinstance(preorder, int) and not isinstance(preorder, bool)
            and node.get("node_id") == f"dom1:{capture}:{preorder}"
            and dom_reading.is_subject_link(node.get("link_key"), subject)
            and isinstance(verdict, str) and (verdict in ADMITTED_VERDICTS or not verdict.startswith("admitted"))
            and node.get("scope") in SCOPES)


def _bound_reading(facts: Mapping[str, Any], body: Any, subject: str) -> bool:
    """Contract 11.6: a reading belongs to this row's fetched bytes and subject: its capture is the body's sha256,
    every node is dom1:<that capture>:<preorder> on an exact subject link, with a closed verdict and scope."""
    if not isinstance(facts.get("outcome"), str):
        return False
    if not isinstance(body, bytes) or facts.get("capture_sha256") != hashlib.sha256(body).hexdigest():
        return False
    if facts.get("outcome") == "read_whole" and facts.get("dom_complete") is not True:
        return False
    capture = facts["capture_sha256"]
    return all(isinstance(node, Mapping) and _bound_node(node, capture, subject) for node in facts.get("nodes") or [])


def _bound_context(reading: Any, body: Any, expected: Mapping[str, Any]) -> bool:
    """Contract 12.3: the reading was computed from this row's own fetch inputs (its context is the expected one and
    its hash is over this body's capture and that context)."""
    return (_get(reading, "context") == expected and isinstance(body, bytes)
            and _get(reading, "context_sha256") == context_sha256(hashlib.sha256(body).hexdigest(), expected))


def _takes_parsers(reader: Callable[..., Any]) -> bool:
    """Contract 12.1: a reader that declares a `parsers` keyword or arbitrary keywords gets the session's owner."""
    return _takes_keyword(reader, "parsers")


def _takes_keyword(reader: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(reader).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind is p.VAR_KEYWORD or (p.name == name and p.kind is not p.POSITIONAL_ONLY)
               for p in parameters)


def _get(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


# ---- fetchers made the same way share pacing, robots and host locks (known_source_read._build_fetchers) ------------


class _HostLocks:
    """One lock per host, made on first use, so requests to one host never overlap across workers."""

    def __init__(self) -> None:
        self._guard, self._locks = threading.Lock(), {}

    def get(self, host: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(host, threading.Lock())


def _serialized(send: Callable[..., Any], locks: _HostLocks, owner: Fetcher) -> Callable[..., Any]:
    """A fetcher's one-request method, run under its host's lock, waited for only until the nearer deadline
    (known_source_read._serialized): past the run's, DeadlineReached; past the page's, the page's cut."""
    def locked(url: str, *args: Any, **kwargs: Any) -> Any:
        lock = locks.get(page_fetch._origin(url)[1].lower())
        left = owner.deadline_left()
        if left is None:
            with lock:
                return send(url, *args, **kwargs)
        if left[0] <= 0 or not lock.acquire(timeout=left[0]):
            if left[1] == "run_deadline":
                raise DeadlineReached
            kind = args[0] if args else kwargs.get("kind", "page")
            return owner.expired_before_send(url, kind, "lock_wait")
        try:
            return send(url, *args, **kwargs)
        finally:
            lock.release()
    return locked


class _SharedFetchState:
    def __init__(self) -> None:
        self.locks, self.robots_cache = _HostLocks(), RobotsCache()
        self.last_sent: dict[str, float] = {}
        self.robots: dict[Any, Any] = {}
        self.blocked: set[str] = set()

    def wire(self, fetcher: Fetcher) -> None:
        fetcher._last_sent, fetcher._robots, fetcher._blocked = self.last_sent, self.robots, self.blocked
        fetcher.robots_cache = self.robots_cache
        fetcher._send = _serialized(fetcher._send, self.locks, fetcher)  # type: ignore[method-assign]


# ---- the session --------------------------------------------------------------------------------------------------


class DonorReadSession:
    """See the module docstring. Thread-safe; every wait is bounded."""

    def __init__(self, policy: Mapping[str, Any], *, deadline: Any, reserve_s: float,
                 approved_subjects: Sequence[str],
                 fetcher_factory: Callable[..., Any] = default_fetcher_factory,
                 reader: Callable[..., Any] | None = None,
                 executor_factory: Callable[[int], Executor] = default_executor_factory,
                 clock: Callable[[], float] | None = None,
                 vendor_receipts: Sequence[Mapping[str, Any]] = (), vendor_run_id: str | None = None,
                 vendor_observed_at: str | None = None) -> None:
        self.policy = dict(policy)
        self.policy_sha256 = policy_sha256(self.policy)
        self._deadline, self._reserve = deadline, float(reserve_s)
        self._approved = list(approved_subjects)
        self._fetcher_factory, self._reader, self._executor_factory = fetcher_factory, reader, executor_factory
        self._owned: tuple[Any, bool, bool] | None = None  # reader, parser-owner and optional vendor-context capability
        self._vendor_receipts, self._vendor_run_id = deepcopy(tuple(vendor_receipts)), vendor_run_id
        self._vendor_observed_at = vendor_observed_at
        self._clock = clock or deadline.clock
        self._window = float(self.policy["local_window_s"])
        self._limits = fetch_limits(self.policy)
        self._budget = SharedRequestBudget(self._limits.max_requests)
        self._ledger = ByteLedger(int(self.policy["byte_ledger_bytes"]))
        self._shared = _SharedFetchState()
        self._cond = threading.Condition()
        self._context: contextvars.Context | None = None
        self._executor: Executor | None = None
        self._abort: Any = None
        self._selection: Selection | None = None
        self._snapshots: list[tuple[str, tuple[str, ...]] | None] = []
        self._arrivals: list[int] = []
        self._rows: list[dict[str, Any]] = []
        self._workers = 0  # submitted worker loops not yet ended
        self._reading = 0  # reads inside the reader (a parse may be running)
        self._started_s: float | None = None  # S
        self._refusal: str | None = None  # sticky: run_reserve, donor_budget or run_deadline
        self._reserve_checked = False
        self._cancelled: str | None = None
        self._discarded: str | None = None
        self._read_error: str | None = None  # stops new picks; reads in flight run on (a denial may still come)
        self.denial: BaseException | None = None  # the first guard denial (kept for the cancel path's log)
        self._failure: BaseException | None = None
        self._result: DonorReadResult | None = None
        self._closed = False
        self._window_closed = False  # stop_at reached in join(): nothing more is read or admitted (11.3)
        self._abandoned = 0  # worker threads still running when close() stopped waiting (11.3)
        self._unresolved = 0  # resolver threads still running when close() stopped waiting, counted per thread (13.3)
        self._parsers = dom_reading.ParserOwner()  # this session's parser children, by their own Popen (11.1)
        self._fetchers: list[Any] = []  # every fetcher made, for denials their resolvers meet late (11.8)

    # -- the clock ----------------------------------------------------------------------------------------------

    def _stop_at(self, now: float) -> float:
        start = self._started_s if self._started_s is not None else now
        return min(start + self._window, self._deadline.deadline_at - self._reserve)

    def left(self) -> float:
        """Seconds left for donor reads: min(deadline.remaining(local donor_read, 90), stop_at - now). Before S it
        is computed as if S were now, without starting the local budget."""
        now = self._clock()
        if self._started_s is None:
            return min(self._deadline.deadline_at - now, self._window, self._stop_at(now) - now)
        local = self._deadline.remaining(local_name=LOCAL_NAME, local_duration=self._window)
        return min(local, self._stop_at(now) - now)

    def _halted(self) -> bool:
        return bool(self._cancelled or self._discarded or self._closed or self.denial is not None
                    or self._failure is not None or (self._abort is not None and self._abort.is_set()))

    def should_stop(self) -> bool:
        """Every fetcher's stop: cancel, discard, close, a failure, a read error, the wave's abort, or no time
        left."""
        return self._halted() or self._read_error is not None or self.left() <= 0

    # -- the wiring's API ---------------------------------------------------------------------------------------

    def start(self) -> None:
        """In the pipeline thread: capture its context for every later thread. Creates no thread."""
        with self._cond:
            if self._context is None:
                self._context = contextvars.copy_context()

    def bind_wave(self, domains: Sequence[str], abort_event: Any) -> Callable[..., None] | None:
        """The offer callable for the approved subjects, in order; None (and the session discarded) otherwise."""
        with self._cond:
            if self._context is None:
                raise RuntimeError("DonorReadSession.start() must run before bind_wave()")
            if self._selection is not None:
                self._discard_locked("wave_rebound")
                return None
            if list(domains) != self._approved:
                self._discard_locked("subject_set_mismatch")
                return None
            self._abort = abort_event
            self._selection = Selection(list(domains), self.policy)
            self._snapshots = [None] * len(self._approved)
        return self.offer

    def offer(self, j: int, domain: str, rows: Iterable[str] | None = None, *,
              snapshot_rows: Iterable[str] | None = None) -> None:
        """Subject j's donor snapshot: the canonical JSON of each donor dict, in raw order."""
        texts = tuple(rows if rows is not None else snapshot_rows or ())
        try:
            parsed = [json.loads(text) for text in texts]
        except (TypeError, ValueError):
            parsed = None
        with self._cond:
            if self._selection is None or self._halted() or self._result is not None:
                return
            if parsed is None or not all(isinstance(row, dict) for row in parsed):
                self._discard_locked("offer_invalid")
                return
            if not (isinstance(j, int) and 0 <= j < len(self._approved)) or domain != self._approved[j] \
                    or self._snapshots[j] is not None:
                self._discard_locked("arrival_mismatch")
                return
            self._snapshots[j] = (domain, texts)
            self._arrivals.append(j)
            self._selection.arrive(j, parsed)
            self._advance_locked()

    def discard(self, reason: str) -> None:
        """Discard every read: join() returns a discarded:<reason> result without rows."""
        with self._cond:
            self._discard_locked(reason)

    def cancel(self, reason: str) -> None:
        """Stop everything now: no request after this, parser children killed; join() returns None."""
        with self._cond:
            if self._cancelled is not None:
                return
            self._cancelled = str(reason)
            self._cond.notify_all()
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        self._parsers.close()

    def accounting(self) -> dict[str, Any]:
        """The session's totals for a RunLog accounting entry (no URLs)."""
        with self._cond:
            in_flight = sum(1 for row in self._rows if row["outcome"] is None)
            return {"requests": self._budget.used, "bytes": self._ledger.charged, "in_flight": in_flight,
                    "abandoned_threads": self._abandoned, "unresolved_resolvers": self._unresolved,
                    "reason": self._cancelled or self._discarded}

    def join(self) -> DonorReadResult | None:
        """Wait until the work ends or stop_at, whichever is first (contract 11.3); None when cancelled; raises a
        guard denial (or an interrupt). At stop_at every unfinished row is LATE and the result is final."""
        # The real-time backstop only ends a wait whose clock does not advance (a fake); with the deadline's own
        # monotonic clock stop_at always comes first, since S is no later than this call.
        backstop = time.monotonic() + self._window + float(self.policy["page_total_s"])
        with self._cond:
            while not self._finished_locked():
                if self._clock() >= self._window_end_locked():
                    self._close_window_locked()
                    break
                if time.monotonic() >= backstop:
                    self._discard_locked("join_timeout")
                    break
                self._cond.wait(WAIT_STEP_S)
            window_closed = self._window_closed
        self._take_late_denials()
        with self._cond:
            result = self._settle_join_locked()
        if window_closed:
            self._parsers.close()  # an in-flight parse is late: its own child is killed, nothing else
        return result

    def _window_end_locked(self) -> float:
        """stop_at on the deadline's clock: min(S + 90, deadline_at - R); before S, deadline_at - R."""
        if self._started_s is None:
            return self._deadline.deadline_at - self._reserve
        return self._stop_at(self._started_s)

    def _close_window_locked(self) -> None:
        self._window_closed = True
        end_s = self._since_start(self._clock())
        for row in self._rows:
            if row["outcome"] is None:
                row.update(outcome=LATE, end_s=end_s)
        self._cond.notify_all()

    def _settle_join_locked(self) -> DonorReadResult | None:
        if self._cancelled is not None:
            return None
        if self.denial is not None:
            raise self.denial
        if self._failure is not None:
            raise self._failure
        if self._result is None:
            if self._read_error is not None:
                self._discard_locked(self._read_error)
            self._result = self._build_result_locked()
        return self._result

    def close(self) -> None:
        """Stop, kill this session's own parser children, and shut the executor down, waiting at most CLOSE_WAIT_S
        and never past the invocation deadline (deadline's clock). Threads are never killed: a thread still running
        then is counted as abandoned_threads (contract 11.3)."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            executor = self._executor
        self._parsers.close()
        if executor is None:
            self._take_late_denials()
            return
        executor.shutdown(wait=False, cancel_futures=True)
        end = time.monotonic() + min(CLOSE_WAIT_S, max(0.0, self._deadline.deadline_at - self._clock()))
        with self._cond:
            while self._workers > 0 and (remaining := end - time.monotonic()) > 0:
                self._cond.wait(min(WAIT_STEP_S, remaining))
            self._abandoned = self._workers
            fetchers = list(self._fetchers)
        # their resolver threads too, within the same bound (11.8); the ones still running are counted (12.6)
        owned = [fetcher for fetcher in fetchers if isinstance(fetcher, Fetcher)]
        for fetcher in owned:
            fetcher.wait_resolvers(max(0.0, end - time.monotonic()))
        with self._cond:
            self._unresolved = sum(fetcher.pending_resolvers() for fetcher in owned)
        self._take_late_denials()
        if not self._abandoned:
            executor.shutdown(wait=True)

    # -- dispatch (under the lock) ------------------------------------------------------------------------------

    def _discard_locked(self, reason: str) -> None:
        if self._discarded is None and self._cancelled is None:
            self._discarded = str(reason)
        self._cond.notify_all()

    def _advance_locked(self) -> None:
        """After an arrival: settle every pick without a fetch under a refusal, or start workers."""
        reason = self._refusal or self._arrival_refusal_locked()
        if reason is not None:
            self._refusal = reason
            self._settle_locked(reason)
        else:
            self._spawn_locked()
        self._cond.notify_all()

    def _arrival_refusal_locked(self) -> str | None:
        assert self._selection is not None
        now = self._clock()
        if self._deadline.deadline_at - now <= 0:
            return "run_deadline"
        if self._started_s is None and not self._reserve_checked and self._selection.pickable():
            self._reserve_checked = True
            margin = self._deadline.deadline_at - self._reserve - now
            if margin < float(self.policy["min_reserve_margin_s"]):
                return "run_reserve"
        if self._started_s is not None and self.left() < float(self.policy["min_pick_left_s"]):
            return "donor_budget"
        return None

    def _pick_refusal_locked(self) -> str | None:
        if self._refusal is not None:
            return self._refusal
        if self._deadline.deadline_at - self._clock() <= 0:
            self._refusal = "run_deadline"
        elif self._started_s is not None and self.left() < float(self.policy["min_pick_left_s"]):
            self._refusal = "donor_budget"
        elif self._budget.used >= self._budget.cap:
            return "request_cap"
        return self._refusal

    def _new_row_locked(self, candidate: Candidate, outcome: str | None) -> dict[str, Any]:
        row = {"id": f"r{len(self._rows) + 1:03d}", "j": candidate.j, "subject": self._approved[candidate.j],
               "donor_index": candidate.index, "rank": candidate.rank, "donor_domain": candidate.donor_domain,
               "outcome": outcome, "attempted": False, "fetch_outcome": None, "status": None, "hops": None,
               "final_key": None, "charset": None, "encoding": None, "encoding_source": None, "body_bytes": None,
               "capture_sha256": None, "parsed": False, "dom_complete": None, "requests": 0, "start_s": None,
               "end_s": None, "nodes": [], "context_sha256": None}
        self._rows.append(row)
        return row

    def _pick_locked(self) -> tuple[Candidate, dict[str, Any]] | None:
        """The next row to fetch, recording every host-capped or refused pick on the way; None when none is left."""
        assert self._selection is not None
        while not self._halted() and self._read_error is None:
            capped, candidate = self._selection.pick()
            for passed in capped:
                self._new_row_locked(passed, "not_attempted:host_cap")
            if candidate is None:
                return None
            reason = self._pick_refusal_locked()
            if reason is not None:
                self._new_row_locked(candidate, f"not_attempted:{reason}")
                continue
            self._selection.dispatch(candidate)
            if self._started_s is None:
                self._deadline.start_local(LOCAL_NAME)
                self._started_s = self._deadline._local_started[LOCAL_NAME]
            row = self._new_row_locked(candidate, None)
            row.update(attempted=True, start_s=self._since_start(self._clock()))
            return candidate, row
        return None

    def _settle_locked(self, reason: str) -> None:
        assert self._selection is not None
        while True:
            capped, candidate = self._selection.pick()
            for passed in capped:
                self._new_row_locked(passed, "not_attempted:host_cap")
            if candidate is None:
                return
            self._new_row_locked(candidate, f"not_attempted:{reason}")

    def _spawn_locked(self) -> None:
        assert self._selection is not None and self._context is not None
        wanted = min(int(self.policy["workers"]) - self._workers, self._selection.available())
        if wanted <= 0 or self._read_error is not None:
            return
        if self._executor is None:
            self._executor = self._context.copy().run(self._executor_factory, int(self.policy["workers"]))
        for _ in range(wanted):
            future = self._context.copy().run(self._executor.submit, self._worker)
            self._workers += 1
            future.add_done_callback(self._worker_done)

    def _worker_done(self, future: Future[Any]) -> None:
        if future.cancelled():  # never ran, so never ended itself
            with self._cond:
                self._workers -= 1
                self._cond.notify_all()

    def _finished_locked(self) -> bool:
        if self._cancelled is not None or self._selection is None:
            return True
        if self._workers > 0:  # also when discarded: a read in flight may still meet a guard denial
            return False
        if self._discarded is not None or self._read_error is not None:
            return True
        if self._halted() or not self._selection.pickable():
            return True
        self._advance_locked()  # work is left and no worker: start one (or settle under a refusal)
        return self._workers == 0 and not self._selection.pickable()

    # -- a worker -----------------------------------------------------------------------------------------------

    def _worker(self) -> None:
        assert self._context is not None
        self._context.copy().run(self._work)

    def _work(self) -> None:
        fetcher = None
        try:
            while True:
                with self._cond:
                    item = self._pick_locked()
                    if item is None:
                        self._workers -= 1
                        self._cond.notify_all()
                        return
                if fetcher is None:
                    fetcher = self._new_fetcher()
                self._read(fetcher, *item)
        except BaseException as error:  # noqa: BLE001 - never a row outcome
            with self._cond:
                self._read_failed_locked(error)
                self._workers -= 1
                self._cond.notify_all()

    def _read_failed_locked(self, error: BaseException) -> None:
        """A guard denial is kept for join() to raise; any other Exception discards the whole session
        (read_error:<type>) and the run goes on; anything else (an interrupt) is raised by join()."""
        if isinstance(error, NetworkGuardDenied):
            if self.denial is None:
                self.denial = error
        elif isinstance(error, Exception):
            if self._read_error is None:
                self._read_error = f"read_error:{type(error).__name__}"
            self._cond.notify_all()
        elif self._failure is None:
            self._failure = error

    def _new_fetcher(self) -> Any:
        fetcher = self._fetcher_factory(self._limits, should_stop=self.should_stop, deadline_remaining=self.left)
        fetcher.should_stop, fetcher.deadline_remaining = self.should_stop, self.left
        fetcher.budget = SharedBudgetView(self._budget)
        fetcher.body_ledger = self._ledger
        if isinstance(fetcher, Fetcher):
            self._shared.wire(fetcher)
        with self._cond:
            self._fetchers.append(fetcher)
        return fetcher

    def _take_late_denials(self) -> None:
        """Contract 11.8: a guard denial a resolver met after its fetch had returned on the DNS timeout is the
        session's denial (fatal), never site availability."""
        with self._cond:
            fetchers = list(self._fetchers)
        for fetcher in fetchers:  # the real Fetcher's API; an injected fake has no resolver threads
            denial = fetcher.late_denial() if isinstance(fetcher, Fetcher) else None
            if denial is not None:
                with self._cond:
                    if self.denial is None:
                        self.denial = denial

    def _since_start(self, moment: float) -> float:
        return round(moment - self._deadline.started_at, 3)

    def _read(self, fetcher: Any, candidate: Candidate, row: dict[str, Any]) -> None:
        before = fetcher.budget.used
        facts: dict[str, Any] = {}
        try:
            fetched = fetcher.fetch_page(candidate.url_from)
        except DeadlineReached:
            outcome = self._cut_label()
        except BudgetExhausted:
            outcome = "unavailable:request_cap"
        else:
            outcome = self._cut_label() if fetched.get("outcome") == "deadline_cut" else _fetch_outcome(fetched)
            facts = self._fetch_facts(fetched)
            if outcome == "fetched":
                facts.update(self._read_page(candidate, fetched))
                outcome = facts.pop("outcome")
        with self._cond:  # after stop_at this changes only the live rows, never the result join() returned
            if outcome not in CUT_LABELS and self._late_locked():  # contract 12.4: a result commits inside the window
                facts, outcome = {**facts, "nodes": [], "dom_complete": None}, LATE
            if not outcome.startswith("read_"):  # only a read keeps nodes, whatever a reader returned with its label
                facts = {**facts, "nodes": []}
            row.update(facts, outcome=outcome, requests=fetcher.budget.used - before,
                       end_s=self._since_start(self._clock()))
            self._cond.notify_all()

    def _late_locked(self) -> bool:
        """At a row's commit: cancelled, closed, window-closed, or the deadline clock at or past stop_at."""
        if self._cancelled or self._closed or self._window_closed:
            return True
        return self._started_s is not None and self._clock() >= self._stop_at(self._started_s)

    def _cut_label(self) -> str:
        """Contract 11.4: what ended a cut fetch. run_deadline only once the global deadline has passed."""
        if self._cancelled is not None or (self._abort is not None and self._abort.is_set()):
            return "unavailable:cancelled"
        if self._deadline.deadline_at - self._clock() > 0:
            return "unavailable:donor_window"
        return "unavailable:run_deadline"

    @staticmethod
    def _fetch_facts(fetched: Mapping[str, Any]) -> dict[str, Any]:
        final_url = fetched.get("final_url")
        body = fetched.get("body")
        return {"fetch_outcome": fetched.get("outcome"), "status": fetched.get("status"), "hops": fetched.get("hops"),
                "final_key": exact_key(final_url) if isinstance(final_url, str) else None,
                "charset": fetched.get("charset"), "body_bytes": len(body) if isinstance(body, bytes) else None}

    def _read_page(self, candidate: Candidate, fetched: Mapping[str, Any]) -> dict[str, Any]:
        url_to = candidate.row.get("url_to")
        if self.should_stop():  # checked again before any parser starts (11.9)
            return {"outcome": self._cut_label(), "nodes": []}
        # a reader that takes `parsers` parses in a child this session owns (12.1); any other gets the 5.4 call
        read = self._reader or dom_reading.read_whole_document
        if self._owned is None or self._owned[0] is not read:
            self._owned = (read, _takes_parsers(read), _takes_keyword(read, "vendor_page_context"))
        owned = {"parsers": self._parsers} if self._owned[1] else {}
        vendor = None
        if self._owned[2]:
            from linkscope.pipeline.donor_reads_record import vendor_context_for_row

            snapshot = self._snapshots[candidate.j]
            raw_rows = [json.loads(text) for text in snapshot[1]] if snapshot is not None else []
            vendor = vendor_context_for_row(candidate.row, subject=self._approved[candidate.j],
                                            donor_index=candidate.index, raw_rows=raw_rows,
                                            vendor_receipts=self._vendor_receipts, run_id=self._vendor_run_id,
                                            observed_at=self._vendor_observed_at)
            if vendor is not None:
                owned["vendor_page_context"] = vendor
                url_to = vendor["url_to"]
        targets = [url_to] if isinstance(url_to, str) else []
        with self._cond:
            self._reading += 1
        try:
            reading = read(fetched["body"], candidate.url_from, targets, subject=self._approved[candidate.j],
                           final_url=fetched.get("final_url"), transport_encoding=fetched.get("charset"),
                           left=self.left, **owned)
        finally:
            with self._cond:
                self._reading -= 1
        encoding = _get(reading, "encoding") or {}
        facts = {"outcome": _get(reading, "outcome"), "dom_complete": _get(reading, "dom_complete"),
                 "capture_sha256": _get(reading, "capture_sha256"),
                 "context_sha256": _get(reading, "context_sha256"), "parsed": bool(_get(reading, "parsed", True)),
                 "encoding": _get(encoding, "decided"), "encoding_source": _get(encoding, "source"),
                 "nodes": [dict(node) for node in _get(reading, "nodes") or []]}
        if vendor is not None:
            facts["vendor_page_context"] = vendor
        subject = self._approved[candidate.j]
        expected = reading_context(candidate.url_from, fetched.get("final_url"), subject, fetched.get("charset"),
                                   targets, vendor_page_context=vendor)
        if not (_bound_reading(facts, fetched["body"], subject) and _bound_context(reading, fetched["body"], expected)):
            # never a copied or stale reading: this row keeps its own capture and context, no node (11.6, 12.3)
            capture = hashlib.sha256(fetched["body"]).hexdigest()
            facts.update(outcome=MISMATCH, dom_complete=None, nodes=[], capture_sha256=capture,
                         context_sha256=context_sha256(capture, expected))
        return facts

    # -- the result ---------------------------------------------------------------------------------------------

    def _subjects_locked(self) -> list[dict[str, Any]]:
        assert self._selection is not None
        subjects = []
        for j, domain in enumerate(self._approved):
            mine = [row for row in self._rows if row["j"] == j]
            subjects.append({"j": j, "subject": domain, **self._selection.stats(j), "selected": len(mine),
                             "attempted": sum(1 for row in mine if row["attempted"]),
                             "outcomes": dict(sorted(Counter(str(row["outcome"]) for row in mine).items()))})
        return subjects

    def _totals_locked(self) -> dict[str, Any]:
        return {"requests": self._budget.used, "request_cap": self._budget.cap, "body_bytes": self._ledger.charged,
                "byte_ledger": self._ledger.total, "ledger_refused": self._ledger.refused,
                "rows": len(self._rows), "attempted": sum(1 for row in self._rows if row["attempted"]),
                "parses": sum(1 for row in self._rows if row["parsed"]),
                "parser_failures": sum(1 for row in self._rows
                                       if str(row["outcome"]).startswith("unavailable:parser_"))}

    def _build_result_locked(self) -> DonorReadResult:
        common = {"policy_id": str(self.policy["policy_id"]), "policy_sha256": self.policy_sha256,
                  "arrivals": list(self._arrivals), "snapshots": list(self._snapshots), "reserve_s": self._reserve}
        if self._discarded is not None or self._selection is None:
            return DonorReadResult(status=f"discarded:{self._discarded or 'not_bound'}", sample_sha256=None, rows=[],
                                   subjects=[], totals=self._totals_locked(), window_start_s=None, stop_at_s=None,
                                   **common)
        subjects = [(domain, [json.loads(text) for text in snapshot[1]] if snapshot is not None else [])
                    for domain, snapshot in zip(self._approved, self._snapshots)]
        started = self._started_s
        return DonorReadResult(
            status="complete", sample_sha256=sample_sha256(subjects, self.policy),
            rows=[dict(row) for row in self._rows], subjects=self._subjects_locked(), totals=self._totals_locked(),
            window_start_s=None if started is None else self._since_start(started),
            stop_at_s=None if started is None else self._since_start(self._stop_at(started)), **common)
