"""Exception identity, failed handoffs and auxiliary ownership at real entrypoints."""

from __future__ import annotations

from contextlib import contextmanager
from threading import Event

import pytest

from linkscope.collect import _exact, engine, enrichment, telemetry
from linkscope.collect._exact_journal import ExactJournal, replay_journals
from linkscope.collect.models import CollectIncompleteError, CollectSourceError, Scratch
from linkscope.pipeline.status import DiagnosticCode
from linkscope.sources.base import SourceTimeout
from tests import test_d02_exact_failure_telemetry as support
from tests import test_d02_exact_parallel_settlement as parallel
from tests.test_d02_exact_failure_telemetry import offline as offline


class Session:
    def __init__(self, error=None):
        self.event = Event()
        self.error = error
        self.discards = 0
        self.joins = 0

    def discard(self):
        self.discards += 1
        self.event.set()
        if self.error is not None:
            raise self.error

    def results(self):
        self.joins += 1
        return {}


def observe_fetch_errors(monkeypatch):
    errors = []
    original = engine._fetch

    def observed(scratch, subject, label, function, **kwargs):
        try:
            return original(scratch, subject, label, function, **kwargs)
        except BaseException as exc:
            if label == "exact_non_spam_refdomains":
                errors.append(exc)
            raise

    monkeypatch.setattr(engine, "_fetch", observed)
    return errors


@pytest.mark.parametrize("suppress", [False, True])
@pytest.mark.parametrize("failure", ["timeout", "credentials"])
def test_capture_cleanup_cannot_replace_or_suppress_acquisition_failure(monkeypatch, tmp_path, suppress, failure):
    provider_error = SourceTimeout("original exact failure")
    later = provider_error if failure == "timeout" else support.response(status=401, body={"error": "rejected"})
    transport = support.ScriptedTransport({support.CLIENT: [support.response(["spam.example"]), later]})
    source = support.new_source(transport)
    errors = observe_fetch_errors(monkeypatch)
    original_capture = source._capture_collection_telemetry
    cleanup_error = RuntimeError("private cleanup detail must not replace primary")
    session = Session(RuntimeError("auxiliary cleanup detail"))
    monkeypatch.setattr(enrichment, "start_aux_session", lambda *a, **k: session)

    @contextmanager
    def capture():
        with original_capture() as captured:
            try:
                yield captured
            except (CollectIncompleteError, CollectSourceError):
                if not suppress:
                    raise cleanup_error

    monkeypatch.setattr(source, "_capture_collection_telemetry", capture)
    result = support.run_collect(source, tmp_path)
    assert not result.ok and result.document is None
    assert result.failure == ("incomplete" if failure == "timeout" else "credentials")
    assert len(errors) == 1 and result.error == str(errors[0])
    assert errors[0].__cause__ is not None
    assert "cleanup detail" not in result.error
    assert session.discards == 1 and session.joins == 0 and session.event.is_set()
    assert [row.measured_units for row in support.exact_rows(source)] == [17]
    assert transport.calls == [(support.CLIENT, 0), (support.CLIENT, 1)]
    assert not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


def test_successful_response_survives_capture_exit_failure(monkeypatch, tmp_path):
    source = support.new_source(support.ScriptedTransport({}))
    original_capture = source._capture_collection_telemetry
    primary = RuntimeError("capture exit failed")
    session = Session(RuntimeError("secondary discard failed"))
    monkeypatch.setattr(enrichment, "start_aux_session", lambda *a, **k: session)

    @contextmanager
    def capture():
        with original_capture() as captured:
            yield captured
        if any(row.endpoint == support.EXACT for row in captured):
            raise primary

    monkeypatch.setattr(source, "_capture_collection_telemetry", capture)
    with pytest.raises(RuntimeError) as caught:
        support.run_collect(source, tmp_path)
    assert caught.value is primary
    assert session.discards == 1 and session.joins == 0
    assert [row.measured_units for row in support.exact_rows(source)] == [31]
    assert not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


@pytest.mark.parametrize("commit_point", ["before", "after"])
def test_primary_credentials_survive_partial_merge_and_commit_failures(monkeypatch, tmp_path, commit_point):
    source, transport, _finished, failures, _order, units, _roles = parallel.staged_failure(monkeypatch, 3, "401")
    original_merge = engine._merge_scratch
    original_commit = source._commit_collection_telemetry
    merges, commits = [], []
    merge_error = RuntimeError("private merge failure")
    commit_error = RuntimeError("private commit failure")

    def merge(target, worker):
        exact = any(row.get("call") == "exact_non_spam_refdomains" for row in worker.call_log)
        original_merge(target, worker)
        if exact:
            host = worker.call_log[0]["subject"]
            merges.append(host)
            if host == parallel.HOSTS[0]:
                target.note(DiagnosticCode.API_PARTIAL_DATA, detail="earlier partial evidence")
                # Seed a known preexisting detail regardless of other fixture
                # diagnostics, so this specifically tests the first-detail rule.
                for diagnostic in target.diagnostics:
                    if diagnostic.get("code") == DiagnosticCode.API_PARTIAL_DATA.value:
                        diagnostic["detail"] = "earlier partial evidence"
                        break
                raise merge_error

    def commit(entries):
        if entries and entries[0].endpoint == support.EXACT:
            value = entries[0].measured_units
            commits.append(value)
            if value == units[1] and commit_point == "before":
                raise commit_error
            original_commit(entries)
            if value == units[1]:
                raise commit_error
        else:
            original_commit(entries)

    monkeypatch.setattr(engine, "_merge_scratch", merge)
    monkeypatch.setattr(source, "_commit_collection_telemetry", commit)
    result = support.run_collect(source, tmp_path)
    assert not result.ok and result.failure == "credentials"
    assert result.error == str(failures[3])
    assert merges == list(parallel.HOSTS)
    assert commits == [units[index] for index in range(4)]
    expected = [units[index] for index in range(4) if commit_point == "after" or index != 1]
    assert [row.measured_units for row in support.exact_rows(source)] == expected
    assert any("accounting may be incomplete" in str(row.get("detail")) for row in result.diagnostics)
    assert any("earlier partial evidence" in str(row.get("detail")) for row in result.diagnostics)
    assert "private merge failure" not in repr(result.diagnostics)
    assert "private commit failure" not in repr(result.diagnostics)
    assert len([row for row in result.call_log if row.get("call") == "exact_non_spam_refdomains"]) == 4
    assert len(transport.calls) == 5
    support.assert_cumulative_accounting(source)


def test_successful_wave_with_broken_commit_fails_but_drains_remaining_siblings(monkeypatch, tmp_path):
    transport = support.ScriptedTransport({
        host: [support.response(units=11 + 10 * index)] for index, host in enumerate(parallel.HOSTS)
    })
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    original_commit = source._commit_collection_telemetry
    primary = RuntimeError("required ledger sink failed")
    commits, applied = [], []
    session = Session(RuntimeError("secondary cleanup failure"))
    monkeypatch.setattr(enrichment, "start_aux_session", lambda *a, **k: session)

    def commit(entries):
        original_commit(entries)
        if entries and entries[0].endpoint == support.EXACT:
            commits.append(entries[0].measured_units)
            if len(commits) == 1:
                raise primary

    monkeypatch.setattr(source, "_commit_collection_telemetry", commit)
    monkeypatch.setattr(_exact, "apply_exact_metric", lambda *args: applied.append(args))
    with pytest.raises(RuntimeError) as caught:
        support.run_collect(source, tmp_path)
    assert caught.value is primary
    assert commits == [11, 21, 31, 41]
    assert [row.measured_units for row in support.exact_rows(source)] == commits
    assert applied == [] and session.discards == 1 and session.joins == 0
    assert not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


def test_nonempty_capture_requires_a_sink(monkeypatch, tmp_path):
    transport = support.ScriptedTransport({})
    source = support.new_source(transport)
    original_phase = engine._run_exact_nonspam_phase

    def missing_sink(*args, **kwargs):
        kwargs["commit_telemetry"] = None
        return original_phase(*args, **kwargs)

    monkeypatch.setattr(engine, "_run_exact_nonspam_phase", missing_sink)
    with pytest.raises(RuntimeError, match="captured telemetry requires a commit sink"):
        support.run_collect(source, tmp_path)
    assert transport.calls == [(support.CLIENT, 0)]
    assert support.exact_rows(source) == []  # observed, but required handoff unavailable
    assert not (tmp_path / "raw.json").exists()


def test_replay_is_one_shot_even_when_both_callbacks_partially_apply():
    """An ambiguous hook is not retried, but independent later slots survive."""
    observed = object()
    target = Scratch()
    journals = [
        ExactJournal(scratch=Scratch(call_log=[{"subject": str(i)}]), telemetry=(observed,), settled=True)
        for i in range(3)
    ]
    primary = CollectIncompleteError(support.CLIENT, "exact_non_spam_refdomains", "original")
    merged, committed = [], []

    def merge(destination, worker):
        merged.append(worker.call_log[0]["subject"])
        telemetry.merge_scratch(destination, worker)
        if len(merged) == 1:
            raise RuntimeError("merge partially applied")

    def commit(entries):
        committed.extend(entries)
        if len(committed) == 1:
            raise RuntimeError("commit partially applied")

    for _attempt in range(2):
        assert replay_journals(journals, target, merge=merge, commit=commit, primary=primary) is primary
    assert merged == ["0", "1", "2"]
    assert committed == [observed, observed, observed]  # distinct observed calls are not deduplicated
    assert target.call_log == [{"subject": str(i)} for i in range(3)]
    assert any("accounting may be incomplete" in note for note in primary.__notes__)
