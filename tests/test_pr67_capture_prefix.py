"""PR 67 repair regressions: Exact-G telemetry prefix preservation.

Verifies that generator/iterator exceptions during telemetry snapshot
materialization do not erase previously yielded observations. Yielded
entries are preserved, marked as incomplete, committed into the ledger
without data loss, and diagnosed with accounting-incomplete warnings.
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import Event
from typing import Any, Sequence

import pytest

from linkscope.collect._exact_journal import (
    _HANDOFF_FAILURE,
    _SNAPSHOT_FAILURE,
    ExactJournal,
    capture_journal,
    replay_journals,
)
from linkscope.collect.models import Scratch
from linkscope.pipeline.status import DiagnosticCode
from linkscope.sources import ahrefs
from tests import test_d02_exact_failure_telemetry as support
from tests.test_d02_exact_failure_telemetry import offline as offline


def _sample_telemetry(
    endpoint: str = ahrefs.COST_KEY_REFDOMAINS_EXACT,
    units: int = 17,
    failed: bool = False,
) -> ahrefs.RequestTelemetry:
    return ahrefs.RequestTelemetry(
        endpoint=endpoint,
        requested_rows=1,
        returned_rows=1,
        per_row_units=1,
        planned_upper_units=units,
        measured_units=units,
        failed=failed,
    )


def test_native_real_accounting_and_17_unit_prefix_preserved_when_iterator_raises_after_charge(tmp_path):
    """Native real accounting preserves 17-unit prefix when iterator raises after charge."""
    transport = support.ScriptedTransport({
        support.CLIENT: [support.response(["spam.example"], units=17)],
    })
    source = support.new_source(transport)
    original_capture = source._capture_collection_telemetry

    @contextmanager
    def failing_capture():
        with original_capture() as buf:
            def generator():
                has_exact = False
                for item in buf:
                    if getattr(item, "endpoint", None) == ahrefs.COST_KEY_REFDOMAINS_EXACT:
                        has_exact = True
                    yield item
                if has_exact:
                    raise RuntimeError("simulated generator failure after charge")

            yield generator()

    source._capture_collection_telemetry = failing_capture  # type: ignore[method-assign]

    # Run collection: exact phase executes native request, charges 17 units into capture buffer,
    # and fails during snapshot iteration.
    result = support.run_collect(source, tmp_path)

    assert result.status is support.ResultStatus.FAILED
    assert not (tmp_path / "raw.json").exists()

    # Yielded 17-unit observation must survive into native source ledger and accounting counters
    exact = support.exact_rows(source)
    assert len(exact) == 1
    assert exact[0].measured_units == 17
    assert exact[0].endpoint == support.EXACT
    assert not exact[0].failed

    # Cumulative native source accounting is fully preserved
    assert sum(row.measured_units for row in exact) == 17
    support.assert_cumulative_accounting(source)

    # Incomplete accounting diagnostic was recorded
    assert any(_SNAPSHOT_FAILURE in str(d.get("detail")) for d in result.diagnostics)


def test_direct_source_accounting_and_17_unit_prefix_preserved():
    """Direct AhrefsSource accounting and 17-unit prefix preserved when iterator raises after charge."""
    transport = support.ScriptedTransport({})
    source = support.new_source(transport)
    record = _sample_telemetry(units=17)

    def failing_generator():
        yield record
        raise RuntimeError("iterator failed after yielding 17-unit record")

    class ExactCaptureSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            yield failing_generator()

    journal = ExactJournal()
    abort = Event()

    with pytest.raises(RuntimeError, match="iterator failed after yielding 17-unit record"):
        with capture_journal(ExactCaptureSource(), journal, abort):
            pass

    assert journal.settled is True
    assert journal.snapshot_failed is True
    assert len(journal.telemetry) == 1
    assert journal.telemetry[0].measured_units == 17

    assert source.measured_units == 0
    assert source.paid_calls == 0

    scratch = Scratch()
    primary = replay_journals(
        [journal],
        scratch,
        merge=lambda d, w: None,
        commit=source._commit_collection_telemetry,
        primary=journal.error,
    )

    assert primary is journal.error
    assert source.measured_units == 17
    assert source.paid_calls == 1
    assert len(source.ledger) == 1
    assert source.ledger[0].measured_units == 17
    support.assert_cumulative_accounting(source)
    assert any(_SNAPSHOT_FAILURE in str(d.get("detail")) for d in scratch.diagnostics)


def test_multiple_yielded_records_prefix_preserved():
    """Multiple yielded telemetry records are preserved when iterator fails midway."""
    records = [_sample_telemetry(units=u) for u in (11, 21, 31)]

    def failing_generator():
        for r in records:
            yield r
        raise ValueError("iterator broken on fourth item")

    class MultiRecordSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            yield failing_generator()

    journal = ExactJournal()
    abort = Event()

    with pytest.raises(ValueError, match="iterator broken on fourth item"):
        with capture_journal(MultiRecordSource(), journal, abort):
            pass

    assert journal.settled is True
    assert journal.snapshot_failed is True
    assert len(journal.telemetry) == 3
    assert [r.measured_units for r in journal.telemetry] == [11, 21, 31]
    assert isinstance(journal.error, ValueError)
    assert abort.is_set()


def test_partial_iterator_failure_with_primary_worker_exception():
    """When worker raises primary error, iterator failure is noted secondarily and prefix is kept."""
    rec = _sample_telemetry(units=17)

    def failing_generator():
        yield rec
        raise ValueError("secondary generator error")

    class FailingSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            yield failing_generator()

    journal = ExactJournal()
    abort = Event()
    primary = RuntimeError("fatal worker network crash")

    with pytest.raises(RuntimeError, match="fatal worker network crash") as exc_info:
        with capture_journal(FailingSource(), journal, abort):
            raise primary

    assert exc_info.value is primary
    assert journal.settled is True
    assert journal.snapshot_failed is True
    assert journal.error is primary
    assert len(journal.telemetry) == 1
    assert journal.telemetry[0].measured_units == 17
    notes = getattr(primary, "__notes__", [])
    assert any("exact-G telemetry snapshot failed" in str(n) for n in notes)


def test_partial_iterator_failure_without_primary_worker_exception():
    """When worker succeeds, iterator failure becomes journal.error and prefix is kept."""
    rec = _sample_telemetry(units=17)

    def failing_generator():
        yield rec
        raise ValueError("standalone generator error")

    class FailingSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            yield failing_generator()

    journal = ExactJournal()
    abort = Event()

    with pytest.raises(ValueError, match="standalone generator error") as exc_info:
        with capture_journal(FailingSource(), journal, abort):
            pass

    assert isinstance(exc_info.value, ValueError)
    assert journal.settled is True
    assert journal.snapshot_failed is True
    assert journal.error is exc_info.value
    assert abort.is_set()
    assert len(journal.telemetry) == 1
    assert journal.telemetry[0].measured_units == 17


def test_generator_success_case():
    """Successful generator yields all records without error or snapshot failure diagnostic."""
    records = [_sample_telemetry(units=u) for u in (10, 20, 30)]

    def normal_generator():
        yield from records

    class CleanSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            yield normal_generator()

    journal = ExactJournal()
    abort = Event()

    with capture_journal(CleanSource(), journal, abort):
        pass

    assert journal.settled is True
    assert journal.snapshot_failed is False
    assert journal.error is None
    assert not abort.is_set()
    assert len(journal.telemetry) == 3
    assert [r.measured_units for r in journal.telemetry] == [10, 20, 30]

    scratch = Scratch()
    committed: list[Any] = []
    primary = replay_journals(
        [journal],
        scratch,
        merge=lambda d, w: None,
        commit=committed.extend,
    )

    assert primary is None
    assert len(committed) == 3
    assert not any("accounting may be incomplete" in str(d.get("detail")) for d in scratch.diagnostics)


def test_broken_iter_acquisition_case_without_and_with_primary_error():
    """An object raising on __iter__ fails cleanly with empty prefix."""
    class BrokenIterable:
        def __iter__(self):
            raise TypeError("cannot create iterator")

    class BrokenSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            yield BrokenIterable()

    # Case A: without primary worker exception
    journal_a = ExactJournal()
    abort_a = Event()
    with pytest.raises(TypeError, match="cannot create iterator"):
        with capture_journal(BrokenSource(), journal_a, abort_a):
            pass

    assert journal_a.settled is True
    assert journal_a.snapshot_failed is True
    assert journal_a.telemetry == ()
    assert isinstance(journal_a.error, TypeError)
    assert abort_a.is_set()

    # Case B: with primary worker exception
    journal_b = ExactJournal()
    abort_b = Event()
    primary = RuntimeError("primary calculation error")
    with pytest.raises(RuntimeError, match="primary calculation error"):
        with capture_journal(BrokenSource(), journal_b, abort_b):
            raise primary

    assert journal_b.settled is True
    assert journal_b.snapshot_failed is True
    assert journal_b.telemetry == ()
    assert journal_b.error is primary
    notes = getattr(primary, "__notes__", [])
    assert any("exact-G telemetry snapshot failed" in str(n) for n in notes)


def test_context_exit_time_appends_and_suppression():
    """Exit-time appends are preserved in snapshot, and suppression attempts do not hide errors."""
    rec1 = _sample_telemetry(units=10)
    rec2 = _sample_telemetry(units=20)

    # Sub-case A: Exit-time appends
    class ExitAppendSource:
        @contextmanager
        def _capture_collection_telemetry(self):
            buf = [rec1]
            try:
                yield buf
            finally:
                buf.append(rec2)

    journal_a = ExactJournal()
    abort_a = Event()
    with capture_journal(ExitAppendSource(), journal_a, abort_a):
        pass

    assert journal_a.settled is True
    assert journal_a.snapshot_failed is False
    assert journal_a.telemetry == (rec1, rec2)

    # Sub-case B: Suppression attempt by capture context manager
    class SuppressingContext:
        def __enter__(self):
            return [rec1]

        def __exit__(self, exc_type, exc_val, exc_tb):
            return True  # attempt to suppress exception

    class SuppressingSource:
        def _capture_collection_telemetry(self):
            return SuppressingContext()

    journal_b = ExactJournal()
    abort_b = Event()
    worker_error = RuntimeError("worker must not be suppressed")

    with pytest.raises(RuntimeError, match="worker must not be suppressed"):
        with capture_journal(SuppressingSource(), journal_b, abort_b):
            raise worker_error

    assert journal_b.settled is True
    assert journal_b.error is worker_error
    assert journal_b.telemetry == (rec1,)


def test_replay_once_semantics_with_preserved_prefix():
    """Settled journal with preserved prefix commits once and rejects double replay."""
    rec1 = _sample_telemetry(units=11)
    rec2 = _sample_telemetry(units=22)
    journal = ExactJournal(
        settled=True,
        snapshot_failed=True,
        telemetry=(rec1, rec2),
    )
    scratch = Scratch()
    committed: list[Any] = []

    # First replay: claims journal and commits telemetry
    primary = replay_journals(
        [journal],
        scratch,
        merge=lambda d, w: None,
        commit=committed.extend,
    )

    assert primary is None
    assert journal.replay_claimed is True
    assert committed == [rec1, rec2]
    assert any("accounting may be incomplete" in str(d.get("detail")) for d in scratch.diagnostics)

    # Second replay: no-op for already-claimed journal
    replay_journals(
        [journal],
        scratch,
        merge=lambda d, w: None,
        commit=committed.extend,
    )

    assert committed == [rec1, rec2]
    # Incomplete accounting detail was not duplicated
    matching = [
        d for d in scratch.diagnostics
        if d.get("code") == DiagnosticCode.API_PARTIAL_DATA.value
        and "accounting may be incomplete" in str(d.get("detail"))
    ]
    assert len(matching) == 1


def test_custom_sink_partially_commits_then_raises():
    """Custom sink that partially commits then throws marks claim, drains siblings, and warns."""
    rec1 = _sample_telemetry(units=10)
    rec2 = _sample_telemetry(units=20)
    rec3 = _sample_telemetry(units=30)

    journal_1 = ExactJournal(settled=True, telemetry=(rec1, rec2))
    journal_2 = ExactJournal(settled=True, telemetry=(rec3,))
    scratch = Scratch()

    sink_error = RuntimeError("disk full on partial commit")
    applied: list[Any] = []

    def failing_commit(entries: Sequence[Any]) -> None:
        for e in entries:
            applied.append(e)
            if len(applied) == 1:
                raise sink_error

    abort = Event()
    primary = replay_journals(
        [journal_1, journal_2],
        scratch,
        merge=lambda d, w: None,
        commit=failing_commit,
        abort=abort,
    )

    assert primary is sink_error
    assert journal_1.replay_claimed is True
    assert journal_2.replay_claimed is True
    assert abort.is_set()

    # journal_1 partially committed (rec1), journal_2 still drained and committed (rec3)
    assert applied == [rec1, rec3]

    # Diagnostics recorded handoff failure
    assert any(_HANDOFF_FAILURE in str(d.get("detail")) for d in scratch.diagnostics)
    notes = getattr(primary, "__notes__", [])
    assert any(_HANDOFF_FAILURE in str(n) for n in notes)

    # Second replay does not re-apply any entries
    replay_journals(
        [journal_1, journal_2],
        scratch,
        merge=lambda d, w: None,
        commit=failing_commit,
    )
    assert applied == [rec1, rec3]
