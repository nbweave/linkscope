"""Invocation-owned exact-G journals, independent of scheduler return values.

Workers own a single indexed slot until the bounded scheduler joins. Only the
coordinator replays slots. A failed handoff is never retried: an injected sink
may already have applied part of it, so its completion is genuinely unknown.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from threading import Event
from typing import Any, Callable, Iterator, Sequence

from linkscope.collect.models import Scratch
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled, check_concurrent_cancellation
from linkscope.pipeline.deadline import current_deadline
from linkscope.pipeline.status import DiagnosticCode
from linkscope.sources.base import ExactNonSpamRefdomains


_HANDOFF_FAILURE = "exact-G journal handoff failed; accounting may be incomplete"
_SNAPSHOT_FAILURE = "exact-G telemetry snapshot failed; accounting may be incomplete"


@dataclass(slots=True)
class ExactJournal:
    scratch: Scratch = field(default_factory=Scratch)
    telemetry: Sequence[Any] = ()
    evidence: ExactNonSpamRefdomains | None = None
    error: BaseException | None = None
    settled: bool = False
    replay_claimed: bool = False
    snapshot_failed: bool = False


def _secondary_note(primary: BaseException, detail: str) -> None:
    try:
        primary.add_note(detail)
    except BaseException:
        # Even a custom exception's broken annotation hook is secondary.
        pass


def is_cancellation(error: BaseException) -> bool:
    return isinstance(error, ConcurrentWorkCancelled) or isinstance(
        error.__cause__, ConcurrentWorkCancelled,
    )


def remember_failure(
    journal: ExactJournal, error: BaseException, abort: Event | None,
) -> BaseException:
    """Signal irreversible failure before capture cleanup, retaining identity."""
    if journal.error is None:
        journal.error = error
    elif journal.error is not error:
        _secondary_note(journal.error, "exact-G worker cleanup also failed")
    if abort is not None and not is_cancellation(journal.error):
        abort.set()
    return journal.error


@contextmanager
def capture_journal(source: Any, journal: ExactJournal, abort: Event | None) -> Iterator[None]:
    """Expose the live buffer before work; never let exit replace/suppress failure."""
    live_captured: Any = ()
    try:
        capture = getattr(source, "_capture_collection_telemetry", None)
        with (capture() if callable(capture) else nullcontext(())) as captured:
            live_captured = captured
            journal.telemetry = captured
            try:
                yield
            except BaseException as exc:
                # Before capture.__exit__, including a slow or failing exit.
                remember_failure(journal, exc, abort)
                raise
        if journal.error is not None:
            raise journal.error
    except BaseException as exc:
        primary = remember_failure(journal, exc, abort)
        if primary is not exc:
            raise primary
        raise
    finally:
        snapshot: list[Any] = []
        try:
            for item in live_captured:
                snapshot.append(item)
        except BaseException as exc:
            journal.snapshot_failed = True
            if journal.error is not None:
                _secondary_note(journal.error, "exact-G telemetry snapshot failed")
            else:
                remember_failure(journal, exc, abort)
                raise
        finally:
            journal.telemetry = tuple(snapshot)
            journal.settled = True


class ExactRequestAbort(Event):
    """The source's private set/is_set seam, not a general-purpose wait event.

    Source request policy signals terminal HTTP errors before the optional
    exact reader can classify them as refusals. Keep that early signal local;
    only an escaping worker exception closes the whole exact wave. Requests
    still observe shared, inherited and generic cancellation before each call.
    """

    def __init__(self, wave: Event, inherited: Event | None) -> None:
        super().__init__()
        self.wave = wave
        self.inherited = inherited

    def abort_with_reason(self, reason: str | None = None) -> None:
        if reason == "http_retry_exhausted":
            return
        if reason in ("credentials", "network_exhausted") or reason is None:
            self.wave.set()

    def set(self) -> None:
        self.wave.set()

    def is_set(self) -> bool:
        check_concurrent_cancellation()
        return (
            self.wave.is_set()
            or (self.inherited is not None and self.inherited.is_set())
        )

    def wait(self, timeout: float | None = None) -> bool:
        raise NotImplementedError("ExactRequestAbort does not support wait()")

    def clear(self) -> None:
        raise NotImplementedError("ExactRequestAbort does not support clear()")

    def check(self) -> None:
        if self.is_set():
            raise ConcurrentWorkCancelled("exact-G collection cancelled before new work")


def primary_worker_error(
    scheduler_error: BaseException, journals: Sequence[ExactJournal],
) -> BaseException:
    """Keep coordinator failures; do not let a sibling cancellation hide cause."""
    if not any(journal.error is scheduler_error for journal in journals):
        return scheduler_error
    return next(
        (
            journal.error for journal in journals
            if journal.error is not None and not is_cancellation(journal.error)
        ),
        scheduler_error,
    )


def _note_handoff_failure(scratch: Scratch, primary: BaseException) -> None:
    _secondary_note(primary, _HANDOFF_FAILURE)
    try:
        scratch.note(DiagnosticCode.API_PARTIAL_DATA, detail=_HANDOFF_FAILURE)
        # Scratch.note retains the first detail for a code. Preserve that
        # detail, but never hide a later required-ledger failure behind it.
        for diagnostic in scratch.diagnostics:
            if diagnostic.get("code") == DiagnosticCode.API_PARTIAL_DATA.value:
                previous = diagnostic.get("detail", "")
                if _HANDOFF_FAILURE not in str(previous):
                    diagnostic["detail"] = f"{previous}; {_HANDOFF_FAILURE}"
                break
    except BaseException:
        pass  # Diagnostic failure is secondary to the preserved exception.


def _handoff_failed(errors: list[BaseException], error: BaseException, abort: Event | None) -> None:
    errors.append(error)
    if abort is not None:
        abort.set()


def _note_snapshot_failure(scratch: Scratch, primary: BaseException | None) -> None:
    if primary is not None:
        notes = getattr(primary, "__notes__", [])
        if not any("accounting may be incomplete" in str(n) for n in notes):
            _secondary_note(primary, _SNAPSHOT_FAILURE)
    try:
        scratch.note(DiagnosticCode.API_PARTIAL_DATA, detail=_SNAPSHOT_FAILURE)
        for diagnostic in scratch.diagnostics:
            if diagnostic.get("code") == DiagnosticCode.API_PARTIAL_DATA.value:
                previous = diagnostic.get("detail", "")
                if _SNAPSHOT_FAILURE not in str(previous):
                    diagnostic["detail"] = f"{previous}; {_SNAPSHOT_FAILURE}" if previous else _SNAPSHOT_FAILURE
                break
    except BaseException:
        pass


def replay_journals(
    journals: Sequence[ExactJournal], scratch: Scratch, *,
    merge: Callable[[Scratch, Scratch], None],
    commit: Callable[[Sequence[Any]], None] | None,
    primary: BaseException | None = None, abort: Event | None = None,
) -> BaseException | None:
    """Attempt every settled handoff once, even after another handoff fails.

    Journal replay and telemetry commit are separate obligations. Claim before
    either callback so a partially applied callback can never be replayed by a
    second unwind. Missing a sink for nonempty capture is a hard failure, not
    optional telemetry. Empty and capture-less sources need no sink.
    """
    failures: list[BaseException] = []
    for journal in journals:
        if not journal.settled or journal.replay_claimed:
            continue
        journal.replay_claimed = True
        try:
            merge(scratch, journal.scratch)
        except BaseException as exc:
            _handoff_failed(failures, exc, abort)
        try:
            if journal.telemetry:
                if not callable(commit):
                    raise RuntimeError("exact-G captured telemetry requires a commit sink")
                commit(journal.telemetry)
        except BaseException as exc:
            _handoff_failed(failures, exc, abort)
    if failures:
        primary = primary if primary is not None else failures[0]
        _note_handoff_failure(scratch, primary)
    if any(journal.snapshot_failed for journal in journals):
        _note_snapshot_failure(scratch, primary)
    return primary


class ExactWave:
    """One invocation's capture owners and exception-safe ordered handoffs.

    The supplied acquire callback keeps source/evidence bindings in _exact.
    This owner never schedules work or publishes metrics. Its worker MUST raise
    so ordered_parallel_map can cancel unstarted tasks and join bounded work.
    """

    def __init__(
        self, source: Any, size: int, scratch: Scratch, *,
        acquire: Callable[[int, ExactJournal, Event], Any],
        merge: Callable[[Scratch, Scratch], None],
        commit: Callable[[Sequence[Any]], None] | None,
        abort_event: Event | None = None,
    ) -> None:
        self.journals = [ExactJournal() for _index in range(size)]
        self.scratch, self.acquire, self.merge, self.commit = scratch, acquire, merge, commit
        self.abort = abort_event if abort_event is not None else Event()
        get_parent = getattr(source, "_collection_abort_event", None)
        self.parent_abort = get_parent() if callable(get_parent) else None
        self.abort_scope = getattr(source, "_collection_abort_scope", None)

    def worker(self, index: int) -> None:
        journal = self.journals[index]
        signal = ExactRequestAbort(self.abort, self.parent_abort)
        try:
            with (self.abort_scope(signal) if callable(self.abort_scope) else nullcontext()):
                signal.check()
                self.acquire(index, journal, self.abort)
            if journal.error is not None:
                # A custom abort scope, like a custom capture scope, must not
                # suppress a worker error and bypass scheduler cancellation.
                raise journal.error
        except BaseException as exc:
            primary = remember_failure(journal, exc, self.abort)
            if primary is not exc:
                raise primary
            raise
        finally:
            journal.settled = True

    def replay(
        self, entries: Sequence[ExactJournal] | None = None,
        primary: BaseException | None = None,
    ) -> BaseException | None:
        return replay_journals(
            self.journals if entries is None else entries, self.scratch,
            merge=self.merge, commit=self.commit, primary=primary, abort=self.abort,
        )

    def failure(self, error: BaseException) -> BaseException:
        self.abort.set()
        primary = primary_worker_error(error, self.journals)
        self.replay(primary=primary)
        return primary

    def require_complete(self) -> None:
        if not all(journal.settled for journal in self.journals):
            raise RuntimeError("exact-G scheduler returned an incomplete subject set")
        errors = [journal.error for journal in self.journals if journal.error is not None]
        if errors:
            # Also fail closed for an injected scheduler swallowing exceptions.
            raise primary_worker_error(errors[0], self.journals)

    def check_acceptance(self) -> None:
        ExactRequestAbort(self.abort, self.parent_abort).check()
        active = current_deadline()
        if active is not None:
            active.check("ahrefs-exact:after-telemetry")
