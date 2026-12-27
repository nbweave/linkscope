# -*- coding: utf-8 -*-
"""Fakes and an independent reference for the live-donor-read falsifiers (contract LIVE-DONOR-READS-20261004 v2,
sections 4, 5 and 8): a fake clock, a fake fetcher factory, a real-reading reader, a recording executor and the
planner's rules re-derived from the contract text alone.

Nothing here opens a socket, resolves a name or writes a file. The modules under test are imported lazily, so a test
fails (ModuleNotFoundError or AttributeError) instead of the whole file failing to collect.

Assumptions beyond the contract's names, each one listed in the falsifier's report:
- DonorReadSession's fetcher_factory is called as known_source_read's factory is, with the session's FetchLimits as
  the first positional argument (or limits=); the session then gives every fetcher the shared request budget
  (`budget`, take()/used), `should_stop`, `deadline_remaining` and one shared `body_ledger` (content_fetch.ByteLedger)
  as attributes or factory keywords. The fake fetcher answers fetch_page(url) as content_fetch.Fetcher does
  (outcome "fetched" with body, final_url, charset and hops; BudgetExhausted / DeadlineReached raised out of it;
  "body_budget_exhausted" when the ledger refuses a body).
- executor_factory(...) returns a concurrent.futures executor; the session picks a row only when a worker starts it
  (no pick is made ahead of execution), so a one-thread executor makes every pick sequence deterministic.
- reader(...) is called once per fetched page, with the arguments the session gives read_whole_document; the
  default reader returns the real dom_reading answer of that call's complete input (body, url_from, targets,
  subject, final URL, transport encoding), computed once per distinct input and never rebound to another;
  Book(stale_reader=True) returns the book's first reading unchanged, a stale reading 11.6/12.3 refuse;
  passthrough reads every page uncached.
- offer(j, domain, snapshot_rows) takes snapshot_rows as the canonical JSON text of each donor dict (sorted keys,
  ensure_ascii=False), in raw order.
- DonorReadResult exposes `rows` (one mapping per selected row with at least "id" (rNNN), "subject",
  "donor_domain" and "outcome"), `subjects` and `sample_sha256`, as attributes or keys.
"""

from __future__ import annotations

import builtins
import copy
import dataclasses
import hashlib
import importlib
import io
import json
import os
import random
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

POLICY_ID = "donor-read-v1"
T_ROWS, C_PER_SUBJECT, HOST_CAP = 40, 12, 2
REQUEST_CAP = 160
BYTE_LEDGER = 50_331_648
PAGE_BYTES = 2_000_000
ROBOTS_BYTES = 512_000
WINDOW_S = 90.0
WAIT_S = 20.0  # every wait in these tests ends; none is expected to come near this
EXECUTOR_PREFIX = "fake-donor-read"
_MISSING = object()

# A ContextVar the tests set in a subject worker and in the pipeline thread (section 3.2).
SUBJECT_PROBE: ContextVar[str | None] = ContextVar("donor_read_subject_probe", default=None)
PIPELINE_PROBE: ContextVar[str | None] = ContextVar("donor_read_pipeline_probe", default=None)


# ---- the modules under test, imported lazily ------------------------------------------------------------------


def dr() -> Any:
    return importlib.import_module("linkscope.pipeline.donor_reads")


def plan() -> Any:
    return importlib.import_module("linkscope.pipeline.donor_read_plan")


def fetch_owner() -> Any:
    return importlib.import_module("linkscope.pagereads.fetch")


def evidence_owner() -> Any:
    return importlib.import_module("linkscope.pagereads.evidence")


def dom() -> Any:
    return importlib.import_module("linkscope.pagereads.dom_reading")


def record_module() -> Any:
    return importlib.import_module("linkscope.pipeline.donor_reads_record")


def field(obj: Any, name: str, default: Any = _MISSING) -> Any:
    """A field of a mapping or an object (DonorReadResult, DomReading and their rows may be either)."""
    if isinstance(obj, Mapping):
        return obj[name] if default is _MISSING else obj.get(name, default)
    return getattr(obj, name) if default is _MISSING else getattr(obj, name, default)


# ---- pages and donors -----------------------------------------------------------------------------------------


def html(body: str, head: str = "") -> bytes:
    return f"<!DOCTYPE html><html><head>{head}</head><body>{body}</body></html>".encode()


def comment(href: str, text: str = "them") -> str:
    return f'<div class="comment"><p>see <a href="{href}">{text}</a></p></div>'


def donor(host: str, path: str = "/p", *, is_spam: Any = False, root: str | None = None, url: str | None = None,
          **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"url_from": url or f"https://{host}{path}", "root_name_source": root or host}
    if is_spam is not _MISSING:
        row["is_spam"] = is_spam
    row.update(extra)
    return row


def no_spam_flag(host: str, path: str = "/p") -> dict[str, Any]:
    return donor(host, path, is_spam=_MISSING)


def snapshot(donors: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(json.dumps(d, sort_keys=True, ensure_ascii=False) for d in donors)


def eligible_donors(prefix: str, count: int, *, start: int = 0) -> list[dict[str, Any]]:
    """count eligible donors, each on its own host."""
    return [donor(f"{prefix}-{i}.example", f"/post-{i}") for i in range(start, start + count)]


# ---- the clock --------------------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._now, self._lock = float(start), threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += float(seconds)

    def set(self, value: float) -> None:
        with self._lock:
            self._now = float(value)


# ---- the fake transport ---------------------------------------------------------------------------------------


@dataclass
class Page:
    """What one url_from does when fetched: its physical requests (robots and redirect hops included), the time it
    takes, an exception it raises after its requests, or a non-fetched answer."""

    requests: int = 2
    body: bytes | None = None
    charset: str | None = None
    duration: float = 0.0
    raises: BaseException | None = None
    answer: dict[str, Any] | None = None


class _OwnBudget:
    """The budget a real Fetcher makes for itself (limits.max_requests): one per fetcher, never shared."""

    def __init__(self, cap: int) -> None:
        self.cap, self.used = cap, 0

    def take(self) -> int:
        if self.used >= self.cap:
            raise fetch_owner().BudgetExhausted
        self.used += 1
        return self.used


class FakeFetcher:
    def __init__(self, book: Book, limits: Any) -> None:
        self.book, self.limits = book, limits
        self.budget: Any = _OwnBudget(getattr(limits, "max_requests", 10 ** 9))
        self.should_stop: Callable[[], bool] | None = None
        self.deadline_remaining: Callable[[], float] | None = None
        self.body_ledger: Any = None
        self.requests: list[dict[str, Any]] = []

    def _step(self) -> None:
        owner = fetch_owner()
        if self.should_stop is not None and self.should_stop():
            raise owner.DeadlineReached
        if self.deadline_remaining is not None and self.deadline_remaining() <= 0:
            raise owner.DeadlineReached

    def fetch_page(self, url: str, chain: list[str] | None = None) -> dict[str, Any]:
        book = self.book
        page, number = book.enter(url, self)
        book.wait_gate()
        owner = fetch_owner()
        for _ in range(page.requests):
            self._step()
            self.budget.take()
            book.sent_one()
        if book.on_fetched is not None:
            book.on_fetched(number, self)
        if page.raises is not None:
            raise page.raises
        if page.duration:
            left = self.deadline_remaining() if self.deadline_remaining is not None else float("inf")
            if page.duration > left:
                book.clock.advance(max(left, 0.0))
                raise owner.DeadlineReached
            book.clock.advance(page.duration)
        hops = max(0, page.requests - 2)
        if page.answer is not None:
            return {**page.answer, "hops": hops}
        body = book.body(url, number, page)
        if self.body_ledger is not None:
            wanted = getattr(self.limits, "max_body_bytes", PAGE_BYTES) + 1
            if not self.body_ledger.reserve(wanted):
                return {"outcome": "body_budget_exhausted", "hops": hops}
            self.body_ledger.settle(wanted, len(body))
        book.done(url)
        if chain is not None:
            chain.append(url)
        return {"outcome": "fetched", "hops": hops, "final_url": evidence_owner().exact_key(url) or url,
                "charset": page.charset, "body": body}


class RecordingExecutor(ThreadPoolExecutor):
    def __init__(self, book: Book, workers: int) -> None:
        super().__init__(max_workers=workers, thread_name_prefix=EXECUTOR_PREFIX)
        self.book = book

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self.book.submits.append(threading.current_thread().name)
        return super().submit(fn, *args, **kwargs)


# Real readings by the COMPLETE input of the call (body, url_from, targets, subject, final URL, transport encoding):
# a reading is a pure function of exactly those, so it is computed once per distinct input and never rebound to
# another (contract 12.7). Deliberately stale readings are an explicit Book(stale_reader=True) opt-in.
_TEMPLATE: dict[Any, Any] = {}
_TEMPLATE_LOCK = threading.Lock()
_UNCACHED = ("abstained:", "unavailable:cancelled")  # decided by the caller's clock, not by the input


def reading_key(args: Sequence[Any], kwargs: Mapping[str, Any]) -> Any:
    """The complete input of one read_whole_document call, however it was passed."""
    names = ("body", "url_from", "targets")
    values = {**dict(zip(names, args)), **{k: v for k, v in kwargs.items() if k in names}}
    return (values["body"], values["url_from"], tuple(values.get("targets") or ()), kwargs.get("subject"),
            kwargs.get("final_url"), kwargs.get("transport_encoding"))


class Book:
    """One session's fakes and everything they saw."""

    def __init__(self, clock: FakeClock, *, threads: int = 1, gated: bool = False,
                 default_body: bytes | None = None, stale_reader: bool = False) -> None:
        self.clock, self.threads = clock, threads
        # True: the reader hands every call this book's first reading unchanged (a stale cross-row reading, which
        # contract 11.6 and 12.3 refuse); False: every call gets the real reading of its own complete input.
        self.stale_reader = stale_reader
        self.pages: dict[str, Page] = {}
        self.default = Page()
        self.default_body = default_body or html(comment("https://client.example/services"))
        self.body_for_call: Callable[[int], bytes] | None = None
        self.on_fetched: Callable[[int, FakeFetcher], None] | None = None
        self.gate = threading.Semaphore(0) if gated else None
        self.cond = threading.Condition()
        self.entered: list[str] = []
        self.finished: list[str] = []
        self.sent = 0
        self.fetchers: list[FakeFetcher] = []
        self.factory_calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.executors: list[RecordingExecutor] = []
        self.executor_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.submits: list[str] = []
        self.probes: list[tuple[str | None, str | None]] = []
        self.reader_calls = 0
        self.reader_active = 0
        self.reader_peak = 0
        self.passthrough = False  # True: every page is read by the real read_whole_document (no cache)
        self.first_reading: Any = None

    # the session's injection points

    def fetcher_factory(self, *args: Any, **kwargs: Any) -> FakeFetcher:
        limits = args[0] if args else kwargs.get("limits")
        fetcher = FakeFetcher(self, limits)
        for name in ("budget", "should_stop", "deadline_remaining", "body_ledger"):
            if name in kwargs:
                setattr(fetcher, name, kwargs[name])
        with self.cond:
            self.factory_calls.append((threading.current_thread().name, args, kwargs))
            self.fetchers.append(fetcher)
        return fetcher

    def executor_factory(self, *args: Any, **kwargs: Any) -> RecordingExecutor:
        executor = RecordingExecutor(self, self.threads)
        self.executor_calls.append((args, kwargs))
        self.executors.append(executor)
        return executor

    def reader(self, *args: Any, **kwargs: Any) -> Any:
        with self.cond:
            self.reader_calls += 1
            self.reader_active += 1
            self.reader_peak = max(self.reader_peak, self.reader_active)
        try:
            if self.passthrough:
                return dom().read_whole_document(*args, **kwargs)
            key = reading_key(args, kwargs)
            with _TEMPLATE_LOCK:
                reading = _TEMPLATE.get(key)
            if reading is None:
                reading = dom().read_whole_document(*args, **kwargs)
                if not str(field(reading, "outcome", "")).startswith(_UNCACHED):
                    with _TEMPLATE_LOCK:
                        _TEMPLATE[key] = reading
            if self.stale_reader:  # the opt-in: this book's first reading, handed to every later call unchanged
                if self.first_reading is None:
                    self.first_reading = reading
                return self.first_reading
            return copy.deepcopy(reading)
        finally:
            with self.cond:
                self.reader_active -= 1

    # the fake transport's bookkeeping

    def page(self, url: str) -> Page:
        return self.pages.get(url, self.default)

    def enter(self, url: str, fetcher: FakeFetcher) -> tuple[Page, int]:
        with self.cond:
            number = len(self.entered)
            self.entered.append(url)
            self.probes.append((SUBJECT_PROBE.get(), PIPELINE_PROBE.get()))
            self.cond.notify_all()
        return self.page(url), number

    def done(self, url: str) -> None:
        with self.cond:
            self.finished.append(url)
            self.cond.notify_all()

    def sent_one(self) -> None:
        with self.cond:
            self.sent += 1

    def body(self, url: str, number: int, page: Page) -> bytes:
        if page.body is not None:
            return page.body
        if self.body_for_call is not None:
            return self.body_for_call(number)
        return self.default_body

    def wait_gate(self) -> None:
        if self.gate is not None and not self.gate.acquire(timeout=WAIT_S):
            raise AssertionError("the test never released this fetch")

    def release(self, count: int) -> None:
        assert self.gate is not None
        for _ in range(count):
            self.gate.release()

    def wait_entered(self, count: int) -> None:
        with self.cond:
            if not self.cond.wait_for(lambda: len(self.entered) >= count, timeout=WAIT_S):
                pytest.fail(f"only {len(self.entered)} of {count} fetches started")

    def executor_threads(self) -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name.startswith(EXECUTOR_PREFIX)]


# ---- driving a session ----------------------------------------------------------------------------------------


@dataclass
class Run:
    session: Any
    deadline: Any
    book: Book
    clock: FakeClock
    domains: list[str]
    abort: threading.Event
    offer: Any = None


def new_session(book: Book, domains: Sequence[str], *, reserve_s: float = 30.0, duration: float = 300.0,
                approved: Sequence[str] | None = None, policy: Any = None) -> Run:
    from linkscope.pipeline.deadline import RunDeadline

    deadline = RunDeadline(duration=duration, clock=book.clock)
    session = dr().DonorReadSession(
        plan().POLICY if policy is None else policy, deadline=deadline, reserve_s=reserve_s,
        approved_subjects=list(domains if approved is None else approved), fetcher_factory=book.fetcher_factory,
        reader=book.reader, executor_factory=book.executor_factory, clock=book.clock)
    return Run(session, deadline, book, book.clock, list(domains), threading.Event())


def start_and_bind(run: Run, domains: Sequence[str] | None = None) -> Any:
    run.session.start()
    run.offer = run.session.bind_wave(list(run.domains if domains is None else domains), run.abort)
    return run.offer


def offer(run: Run, j: int, donors: Sequence[Mapping[str, Any]]) -> None:
    assert run.offer is not None, "bind_wave returned no offer for the approved subjects"
    run.offer(j, run.domains[j], snapshot(donors))


def call_with_timeout(fn: Callable[[], Any], what: str, timeout: float = WAIT_S) -> Any:
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as error:  # noqa: BLE001 - handed back to the test thread
            box["error"] = error

    thread = threading.Thread(target=target, name=f"test-{what}", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        pytest.fail(f"{what} did not return within {timeout} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def join(run: Run) -> Any:
    return call_with_timeout(run.session.join, "join()")


def close(run: Run) -> None:
    call_with_timeout(run.session.close, "close()")


def run_wave(book: Book, subjects: Sequence[tuple[str, Sequence[Mapping[str, Any]]]], *,
             order: Sequence[int] | None = None, reserve_s: float = 30.0, duration: float = 300.0,
             before_offer: Callable[[Run, int], None] | None = None) -> tuple[Any, Run]:
    """Start, bind, offer every subject (in `order`), join and close; returns (result, run)."""
    domains = [domain for domain, _ in subjects]
    run = new_session(book, domains, reserve_s=reserve_s, duration=duration)
    start_and_bind(run)
    for j in (range(len(subjects)) if order is None else order):
        if before_offer is not None:
            before_offer(run, j)
        offer(run, j, subjects[j][1])
    try:
        result = join(run)
    finally:
        close(run)
    return result, run


def rows(result: Any) -> list[Any]:
    return list(field(result, "rows"))


def outcomes(result: Any, subject: str | None = None) -> Counter[str]:
    return Counter(field(r, "outcome") for r in rows(result) if subject is None or field(r, "subject") == subject)


def read_count(counter: Mapping[str, int]) -> int:
    return sum(n for outcome, n in counter.items() if outcome.startswith("read_"))


def dispatched(result: Any, subject: str | None = None) -> int:
    """Selected rows that used quota: every row except a host-cap refusal."""
    return sum(n for outcome, n in outcomes(result, subject).items() if outcome != "not_attempted:host_cap")


# ---- an independent reference of section 4 -----------------------------------------------------------------------


def ref_reservations(n: int) -> list[int]:
    return [min(C_PER_SUBJECT, T_ROWS // n + (1 if j < T_ROWS % n else 0)) for j in range(n)]


def ref_quotas(sizes: Sequence[int]) -> list[int]:
    n = len(sizes)
    q = [min(size, b) for size, b in zip(sizes, ref_reservations(n))]
    left = T_ROWS - sum(q)
    while left > 0:
        moved = False
        for j in range(n):
            if left > 0 and q[j] < min(sizes[j], C_PER_SUBJECT):
                q[j] += 1
                left -= 1
                moved = True
        if not moved:
            break
    return q


def ref_rank_key(domain: str, url_from: str) -> str:
    key = evidence_owner().exact_key(url_from)
    text = f"{POLICY_ID}|{plan().policy_sha256()}|{domain}|{key}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ref_order(domain: str, donors: Sequence[Mapping[str, Any]]) -> list[int]:
    """Indices of the eligible donors in the contract's order: the sha256 text, then the donor index."""
    eligible = [i for i, d in enumerate(donors) if ref_reason(d) is None]
    return sorted(eligible, key=lambda i: (ref_rank_key(domain, donors[i]["url_from"]), i))


def ref_reason(row: Mapping[str, Any]) -> str | None:
    from urllib.parse import urlsplit

    if row.get("is_spam") is not False:
        return "spam_or_unknown"
    if evidence_owner().target_safety(row["url_from"]) is not None:
        return "url_rule"
    if fetch_owner().messaging_host(urlsplit(row["url_from"]).hostname):
        return "messaging_host"
    return None


def seeded(seed: int) -> random.Random:
    return random.Random(seed)


# ---- no file is written -------------------------------------------------------------------------------------------


class WriteSpy:
    """Records every open for writing by path (builtins.open, io.open, os.open) while installed; a real parse in
    its child process opens pipe descriptors, which are not files."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.writes: list[str] = []
        real_open, real_os_open = builtins.open, os.open

        def spy_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            # an int is an already open descriptor (a pipe to or from a parser child), never a file written by path
            if any(flag in mode for flag in "wax+") and not isinstance(file, int):
                self.writes.append(str(file))
            return real_open(file, mode, *args, **kwargs)

        def spy_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> Any:
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                self.writes.append(str(path))
            return real_os_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", spy_open)
        monkeypatch.setattr(io, "open", spy_open)
        monkeypatch.setattr(os, "open", spy_os_open)


def strings(value: Any, seen: set[int] | None = None) -> Iterable[str]:
    """Every str (and decoded bytes) reachable from a result through mappings, sequences, dataclasses and
    namespaces (never through arbitrary objects such as a fetcher or a callable)."""
    seen = set() if seen is None else seen
    if id(value) in seen:
        return
    seen.add(id(value))
    if isinstance(value, str):
        yield value
    elif isinstance(value, (bytes, bytearray)):
        yield bytes(value).decode("latin-1")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from strings(key, seen)
            yield from strings(item, seen)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from strings(item, seen)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for item in dataclasses.fields(value):
            yield from strings(getattr(value, item.name, None), seen)
    elif isinstance(value, SimpleNamespace):
        yield from strings(vars(value), seen)
