"""Private lifetime and snapshot ownership for one Ahrefs exact-G envelope.

A constructor supplies one legacy direct-use envelope. Only the collector's
post-preflight scope renews it; a method call, date change, cache miss or failed
attempt never does. Accounting and the source's wall-clock state are separate
and are deliberately not reset here.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import date
from types import ModuleType
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Sequence

if TYPE_CHECKING:
    from linkscope.sources.ahrefs import AhrefsSource
    from linkscope.sources.base import BacklinkStatsPair, ExactNonSpamRefdomains


@dataclass(frozen=True, eq=False)
class Snapshot:
    """Identity, not just equal counts, binds an observation to its work."""

    on: date
    total: int


@dataclass
class Work:
    snapshot: Snapshot
    running: bool = True
    result: ExactNonSpamRefdomains | None = None
    error: BaseException | None = None


@dataclass(frozen=True)
class Envelope:
    rows: int
    subjects: int
    row_cap: int | None
    price: int
    units: int


@dataclass(eq=False)
class Capsule:
    source: object
    invocation: object
    on: date | None
    envelope: Envelope
    accepted: bool = False
    consumed: bool = False
    token: Token[Any] | None = None


@dataclass(eq=False)
class State:
    budget: int
    on: date | None = None
    subjects: int | None = None
    managed: bool = False
    closed: bool = False
    operations: int = 0
    legacy_reserve_floor: int = 0
    observed: set[str] = field(default_factory=set)
    reading: set[str] = field(default_factory=set)
    snapshots: dict[str, Snapshot] = field(default_factory=dict)
    work: dict[str, Work] = field(default_factory=dict)
    capsule: Capsule | None = None
    bounded: bool = False
    cohort: dict[str, Snapshot] = field(default_factory=dict)
    attempted_rows: int = 0
    attempted_units: int = 0
    observed_units: int = 0
    observed_entries: set[int] = field(default_factory=set)
    diagnostic_generation: int = 0
    diagnostic_reasons: list[dict[str, Any]] = field(default_factory=list)
    diagnostic_outcomes: dict[str, int | None] = field(default_factory=dict)


_RUN: ContextVar[tuple[object, State] | None] = ContextVar("ahrefs_exact_run", default=None)
_WORK: ContextVar[tuple[object, State, str, Work] | None] = ContextVar(
    "ahrefs_exact_work", default=None,
)
_INVOCATION: ContextVar[object | None] = ContextVar("exact_collection_invocation", default=None)
_EVALUATING: ContextVar[Capsule | None] = ContextVar("exact_preflight_evaluating", default=None)
_PENDING: ContextVar[Capsule | None] = ContextVar("exact_preflight_pending", default=None)


class EnvelopeRefused(Exception):
    """Private control flow; never a provider error or a retry opportunity."""


@contextmanager
def collection_invocation() -> Iterator[None]:
    """A fresh identity per call, including nested and concurrent calls."""
    token = _INVOCATION.set(object())
    try:
        yield
    finally:
        _INVOCATION.reset(token)


def prepare_preflight(
    self: AhrefsSource, *, on: date | None, rows: int, subjects: int,
    row_cap: int | None, price: int, units: int,
) -> Callable[[bool], None]:
    """Capture the evaluated ceiling before provider measurement can mutate it.

    Reentrant evaluations have no fallback authority and cannot replace the
    outer evaluation's capsule. Context-local slots isolate concurrent calls.
    """
    invocation = _INVOCATION.get()
    if invocation is None or _EVALUATING.get() is not None:
        return lambda accepted: None
    capsule = Capsule(self, invocation, on, Envelope(rows, subjects, row_cap, price, units))
    evaluating = _EVALUATING.set(capsule)
    _PENDING.set(None)
    finished = False

    def finish(accepted: bool) -> None:
        nonlocal finished
        if finished:
            return
        finished = True
        _EVALUATING.reset(evaluating)
        capsule.accepted = accepted
        capsule.token = _PENDING.set(capsule if accepted else None)

    return finish


def _consume_preflight(self: AhrefsSource, *, on: date, subjects: int) -> Capsule | None:
    capsule = _PENDING.get()
    if (
        capsule is None or capsule.source is not self or not capsule.accepted
        or capsule.consumed or capsule.invocation is not _INVOCATION.get()
        or capsule.token is None
    ):
        return None
    try:
        # A copied Context has the same capsule object but cannot reset the
        # original Context's token. Failed theft must leave its owner usable.
        _PENDING.reset(capsule.token)
    except (ValueError, RuntimeError):
        return None
    capsule.consumed = True
    if (
        capsule.on != on or capsule.envelope.subjects != subjects
        or capsule.envelope.rows != self.exact_nonspam_row_budget
        or capsule.envelope.row_cap != self._plan.row_cap
        or capsule.envelope.price != self._per_row_table()["refdomains-exact-nonspam"]
    ):
        capsule.accepted = False
        return None
    return capsule


def initialize(
    self: AhrefsSource, *, on: date | None = None,
    subjects: int | None = None, managed: bool = False,
) -> State:
    """Install only collection-scoped fields, under the source lock on reuse.

    Keep the historical private diagnostic/cache names for callers inspecting
    reservations. They are not cumulative accounting counters.
    """
    state = State(
        budget=max(0, int(self.exact_nonspam_row_budget or 0)),
        on=on, subjects=subjects, managed=managed,
        diagnostic_generation=getattr(self, "_exact_run_state_value", State(0)).diagnostic_generation + 1,
    )
    self._exact_run_state = state
    self._live_refdomains = {}
    self._exact_nonspam_reservations = {}
    self._exact_nonspam_rows_reserved = 0
    self._admitted_exact_nonspam_hosts = set()
    self._exact_nonspam_budget_refused = False
    return state


def usable(self: AhrefsSource, state: State) -> bool:
    if state is not self._ensure_exact_run_state() or state.closed:
        return False
    return not state.managed or _RUN.get() == (self, state)


def budget(self: AhrefsSource) -> int:
    state = self._ensure_exact_run_state()
    if not usable(self, state):
        return 0
    # Raising the public setting during a run cannot enlarge its admitted
    # authority. Lowering it remains restrictive. The next admitted collection
    # takes a new ceiling, after the unchanged preflight has evaluated it.
    return min(state.budget, max(0, int(self.exact_nonspam_row_budget or 0)))


@contextmanager
def collection_scope(
    self: AhrefsSource, api: ModuleType, *, on: date, subjects: int,
) -> Iterator[None]:
    """Optional collector capability, entered only after successful preflight.

    Concurrent/reentrant collections on one instance are unsupported: refuse
    rather than overwrite another run's evidence or grant it a fresh ceiling.
    Copied worker contexts share this identity; arbitrary foreign threads do
    not. A retained in-flight operation also prevents renewal after an abnormal
    caller failed to join its workers. Normal collection joins them first.
    """
    with self._state_lock:
        capsule = _consume_preflight(self, on=on, subjects=max(1, subjects))
        previous = self._ensure_exact_run_state()
        if (previous.managed and not previous.closed) or previous.operations:
            if capsule is not None:
                capsule.accepted = False
            raise api.SourceError("Ahrefs source already has an active collection or exact operation")
        previous.closed = True
        state = initialize(self, on=on, subjects=max(1, subjects), managed=True)
        state.capsule = capsule
    token = _RUN.set((self, state))
    try:
        yield
    finally:
        try:
            with self._state_lock:
                state.closed = True
                state.snapshots.clear()
                state.work.clear()
                self._live_refdomains.clear()
                # Preserve the last reservation/refusal diagnostics. Their
                # authority is closed; a new scope, never a reader, resets them.
        finally:
            _RUN.reset(token)


def snapshot(
    self: AhrefsSource, state: State, host: str, *, on: date | None = None,
) -> Snapshot | None:
    """Return a still-current proof. Caller holds the source lock.

    Old low-level tests populate _live_refdomains directly. Preserve that
    private seam ONLY in a fresh, unmanaged constructor envelope, for a host
    that has never had a production observation attempt. Managed runs and
    invalidated production observations can never fall back to a bare count.
    """
    if not usable(self, state) or host in state.reading:
        return None
    day = on if on is not None else state.on
    if day is None:
        day = self._host_day(host, None)[1]
    if state.on is None:
        state.on = day
    if day != state.on:
        return None
    total = self._live_refdomains.get(host)
    if type(total) is not int or total < 0:
        return None
    proof = state.snapshots.get(host)
    if proof is None and not state.managed and host not in state.observed:
        proof = Snapshot(day, total)
        state.snapshots[host] = proof
    if proof is None or proof.on != day or proof.total != total:
        return None
    return proof


def raw_total(body: Any) -> int | None:
    """Strict exact evidence, without changing the shared scalar parser.

    Accept JSON integers, finite integral floats and integer strings without
    lossy conversion. Booleans, fractions, errors and missing envelopes are not
    populations, even when the legacy ordinary-metric parser coerces them.
    """
    if not isinstance(body, Mapping) or "error" in body or "errors" in body:
        return None
    metrics = body.get("metrics")
    if not isinstance(metrics, Mapping) or "error" in metrics or "errors" in metrics:
        return None
    raw = metrics.get("live_refdomains")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        if not raw.is_integer():
            return None
    elif not isinstance(raw, (int, str)):
        return None
    try:
        total = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return total if total >= 0 else None


def backlink_stats(
    self: AhrefsSource, api: ModuleType, target: str, *,
    today: date | str | None = None, year_ago: date | str | None = None,
) -> BacklinkStatsPair:
    """Invalidate before either request; publish only the complete fresh pair."""
    host, day = self._host_day(target, today)
    past = api.as_date(year_ago, api.year_ago_of(day))
    with self._state_lock:
        state = self._ensure_exact_run_state()
        context = _RUN.get()
        if (
            (state.managed and not state.closed and not usable(self, state))
            or (context is not None and context[0] is self and not usable(self, context[1]))
            or host in state.reading
        ):
            raise api.SourceError("overlapping Ahrefs aggregate observation is unsupported")
        state.operations += 1
        state.reading.add(host)
        state.observed.add(host)
        state.snapshots.pop(host, None)
        self._live_refdomains.pop(host, None)
        if state.on is None:
            state.on = day
    try:
        now_body = self._request(
            api.PATHS["backlinks-stats"],
            {"target": host, "date": day.isoformat(), "mode": "subdomains"},
            cost_key="backlinks-stats", rows=1,
        )
        past_body = self._request(
            api.PATHS["backlinks-stats"],
            {"target": host, "date": past.isoformat(), "mode": "subdomains"},
            cost_key="backlinks-stats", rows=1,
        )
        pair = api.BacklinkStatsPair(
            today=api.parse_backlink_stats(now_body, host, day),
            year_ago=api.parse_backlink_stats(past_body, host, past),
        )
        total = raw_total(now_body)
        with self._state_lock:
            if (
                usable(self, state) and day == state.on
                and total is not None and not pair.today.partial
                and type(pair.today.live_refdomains) is int
                and pair.today.live_refdomains == total
                and pair.today.on == day
                and api.normalize_host(pair.today.target) == host
            ):
                state.snapshots[host] = Snapshot(day, total)
                self._live_refdomains[host] = total
        return pair
    finally:
        with self._state_lock:
            state.reading.discard(host)
            state.operations -= 1


@contextmanager
def work_scope(
    self: AhrefsSource, state: State, host: str, work: Work,
) -> Iterator[None]:
    """Bind the unchanged pagination delegate to an immutable population."""
    token = _WORK.set((self, state, host, work))
    try:
        yield
    finally:
        _WORK.reset(token)


def current_work(self: AhrefsSource, host: str) -> Work | None:
    """Reject stale work before/after each page; never mint a private attempt.

    A run-sticky refusal intentionally voids in-flight direct-API
    enumerations. Ordinary collection reserves atomically; bounded collection
    also checks the refusal before applying any staged cohort metrics.
    """
    bound = _WORK.get()
    if bound is None or bound[0] is not self or bound[2] != host:
        return None
    _, state, _, work = bound
    with self._state_lock:
        if (
            not work.running or not usable(self, state)
            or self._exact_nonspam_budget_refused
            or snapshot(self, state, host) is not work.snapshot
            or self._exact_nonspam_rows_reserved > budget(self)
        ):
            return None
        return work


DIAGNOSTIC_REASONS = frozenset({
    "envelope_refused", "aggregate_unavailable", "aggregate_row_limit",
    "row_budget_exhausted", "unit_budget_exhausted", "observed_units_exceeded",
    "invalid_page", "http_refused",
})


def note(self: AhrefsSource, reason: str, *, host: str | None = None, status: int | None = None) -> None:
    """Finite observations only; never change admission or accounting."""
    with self._state_lock:
        state = self._ensure_exact_run_state()
        if not state.managed or state.closed or reason not in DIAGNOSTIC_REASONS:
            return
        bound = _WORK.get()
        if host is None and bound is not None and bound[:2] == (self, state):
            host = bound[2]
        row = {"reason": reason, "subject": host, "http_status": status}
        if row not in state.diagnostic_reasons and len(state.diagnostic_reasons) < 64:
            state.diagnostic_reasons.append(row)


def diagnostics(self: AhrefsSource) -> dict[str, Any]:
    """Snapshot of this collection, retained after closure, without source objects."""
    with self._state_lock:
        state = self._ensure_exact_run_state()
        return {
            "generation": state.diagnostic_generation, "managed": state.managed,
            "bounded": state.bounded, "budget_refused": self._exact_nonspam_budget_refused,
            "row_budget": state.budget, "attempted_rows": state.attempted_rows,
            "attempted_units": state.attempted_units, "observed_units": state.observed_units,
            "unit_budget": None if state.capsule is None else state.capsule.envelope.units,
            "reasons": [dict(row) for row in state.diagnostic_reasons],
            "reader_results": dict(state.diagnostic_outcomes),
        }


def _record_refusal(self: AhrefsSource, reason: str = "envelope_refused") -> None:
    note(self, reason)
    refusal_fn = getattr(self, "_record_exact_nonspam_budget_refusal", None)
    if callable(refusal_fn):
        refusal_fn()
    else:
        self._exact_nonspam_budget_refused = True


def reserve_unique_hosts(self: AhrefsSource, hosts: Sequence[str]) -> bool:
    """Revalidate the union; charge only incremental high-water reservations.

    Caller holds the state lock. Shrinking evidence never refunds authority.
    Validate every previously admitted host too: refreshing A must not let a
    later admission of B rely on A's old, smaller reservation. The collector
    also supplies the preflight domain count, bounding per-subject probes.
    """
    state = self._ensure_exact_run_state()
    if not usable(self, state) or self._exact_nonspam_budget_refused:
        return False
    if state.bounded:
        if not set(hosts).issubset(state.cohort) or not bounded_valid(self, state):
            _record_refusal(self)
            return False
        return True
    previous = self._exact_nonspam_reservations
    proposed = dict(previous)
    for host in dict.fromkeys((*previous, *hosts)):
        proof = snapshot(self, state, host)
        work = state.work.get(host)
        if proof is None or (work is not None and work.snapshot is not proof):
            _record_refusal(self, "aggregate_unavailable")
            return False
        proposed[host] = max(previous.get(host, 0), proof.total)
    required = sum(proposed.values())
    proposed_reserved = required + state.legacy_reserve_floor
    row_budget = self._exact_nonspam_budget()
    if (
        proposed_reserved > row_budget
        or (state.subjects is not None and len(proposed) > state.subjects)
    ):
        _record_refusal(self, "aggregate_row_limit" if proposed_reserved > row_budget else "envelope_refused")
        return False
    self._exact_nonspam_reservations = proposed
    self._exact_nonspam_rows_reserved = proposed_reserved
    self._admitted_exact_nonspam_hosts.update(hosts)
    return True


_reserve_unique_hosts = reserve_unique_hosts


def admit_bounded(self: AhrefsSource, hosts: Sequence[str]) -> bool:
    """Only the first fully observed managed cohort can use its paid envelope."""
    state = self._ensure_exact_run_state()
    capsule = state.capsule
    unique = tuple(dict.fromkeys(hosts))
    if (
        not state.managed or not usable(self, state) or capsule is None
        or not capsule.accepted or not capsule.consumed or state.bounded
        or capsule.envelope.price <= 0 or capsule.envelope.units <= 0
        or state.work or self._exact_nonspam_reservations
        or not unique or len(unique) > capsule.envelope.subjects
    ):
        return False
    proofs = {host: snapshot(self, state, host) for host in unique}
    if any(proof is None for proof in proofs.values()):
        return False
    if sum(proof.total for proof in proofs.values() if proof is not None) <= budget(self):
        return False
    state.bounded = True
    state.cohort = {host: proof for host, proof in proofs.items() if proof is not None}
    self._admitted_exact_nonspam_hosts.update(unique)
    return True


def bounded_valid(self: AhrefsSource, state: State) -> bool:
    capsule = state.capsule
    return bool(
        usable(self, state) and capsule is not None and capsule.accepted and capsule.consumed
        and capsule.invocation is _INVOCATION.get()
        and state.attempted_rows <= min(budget(self), capsule.envelope.rows)
        and state.attempted_units <= capsule.envelope.units
        and state.observed_units <= capsule.envelope.units
        and self._plan.row_cap == capsule.envelope.row_cap
        and self._per_row_table()["refdomains-exact-nonspam"] == capsule.envelope.price
        and all(snapshot(self, state, host) is proof for host, proof in state.cohort.items())
    )


def bounded_accepted(self: AhrefsSource) -> bool:
    with self._state_lock:
        state = self._ensure_exact_run_state()
        if not state.bounded:
            return True
        if self._exact_nonspam_budget_refused or not bounded_valid(self, state):
            if state.capsule is not None and state.observed_units > state.capsule.envelope.units:
                note(self, "observed_units_exceeded")
            if state.capsule is not None and state.attempted_units > state.capsule.envelope.units:
                note(self, "unit_budget_exhausted")
            _record_refusal(self)
            return False
        return True


def page_grant(self: AhrefsSource, desired: int) -> int:
    with self._state_lock:
        state = self._ensure_exact_run_state()
        capsule = state.capsule
        if capsule is None or not bounded_accepted(self):
            return 0
        remaining_units = capsule.envelope.units - state.attempted_units
        remaining_rows = min(budget(self), capsule.envelope.rows) - state.attempted_rows
        grant = min(
            desired, remaining_rows,
            remaining_units // capsule.envelope.price,
        )
        if remaining_units < 50 or grant <= 0:
            if remaining_rows <= 0:
                note(self, "row_budget_exhausted")
            if remaining_units < 50 or remaining_units // capsule.envelope.price <= 0:
                note(self, "unit_budget_exhausted")
            _record_refusal(self)
            return 0
        return grant


def debit_attempt(
    self: AhrefsSource, api: ModuleType, *, path: str, params: Mapping[str, Any],
    cost_key: str | None, rows: int, per_row: int | None, charge: bool,
) -> State | None:
    """Debit authority, independently of successful-response telemetry."""
    if cost_key != api.COST_KEY_REFDOMAINS_EXACT:
        return None
    with self._state_lock:
        state = self._ensure_exact_run_state()
        if not state.bounded:
            return None
        capsule = state.capsule
        host = params.get("target")
        if (
            capsule is None or not bounded_accepted(self)
            or not isinstance(host, str) or current_work(self, host) is None
            or path != api.PATHS["refdomains"] or not charge
            or type(rows) is not int or rows <= 0 or params.get("limit") != rows
            or per_row != capsule.envelope.price
            or rows > page_grant(self, rows)
        ):
            _record_refusal(self)
            raise EnvelopeRefused()
        state.attempted_rows += rows
        state.attempted_units += max(50, capsule.envelope.price * rows)
        return state


def observe_response(self: AhrefsSource, api: ModuleType, state: State) -> None:
    """Never clip billing evidence, even when it disproves the request model."""
    capture = api._TELEMETRY_CAPTURE.get()
    entries = capture[1] if capture is not None and capture[0] is self else self.ledger
    with self._state_lock:
        if not entries:
            _record_refusal(self)
            return
        # Copied contexts may share the live capture list. Scan unseen entries
        # rather than assuming its last append belongs to this response.
        oversized = False
        for telemetry in entries:
            identity = id(telemetry)
            if telemetry.endpoint == api.COST_KEY_REFDOMAINS_EXACT and identity not in state.observed_entries:
                state.observed_entries.add(identity)
                state.observed_units += telemetry.measured_units
                oversized = oversized or telemetry.returned_rows > telemetry.requested_rows
        if oversized or not bounded_valid(self, state):
            if oversized:
                note(self, "invalid_page")
            if state.capsule is not None and state.observed_units > state.capsule.envelope.units:
                note(self, "observed_units_exceeded")
            _record_refusal(self)
