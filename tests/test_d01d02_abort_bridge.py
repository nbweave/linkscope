"""Workstream C: Combined abort classification bridge regressions.

Verifies the integration of D01 (refusal ledger & worker abort classification)
and D02 (exact-G parallel journals & failure telemetry).
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import Barrier, Event

import pytest

from linkscope.collect import engine
from linkscope.collect._exact_journal import ExactJournal, capture_journal
from linkscope.collect.constants import FAILURE_CREDENTIALS, FAILURE_INCOMPLETE
from linkscope.pipeline.concurrency import (
    concurrent_cancellation,
    ordered_parallel_map,
)
from linkscope.pipeline.deadline import RunDeadline, activate_run_deadline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources import ahrefs
from tests import test_d02_exact_failure_telemetry as support
from tests import test_d02_exact_parallel_settlement as settlement
from tests.test_d02_exact_failure_telemetry import offline as offline

HOSTS = (support.CLIENT, *support.RIVALS)


@pytest.mark.parametrize("status", [400, 404, 429, 500])
def test_bridge_serial_optional_refusal_keeps_healthy_siblings(status, tmp_path):
    """Combined tree: serial optional refusal keeps prior charges and healthy siblings."""
    transport = support.ScriptedTransport({
        support.CLIENT: [
            support.response(["spam.example"]),
            support.response(status=status, body={"error": "optional refusal"}),
        ]
    })
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)

    assert result.ok and result.document is not None
    assert "referring_domains_non_spam" not in result.document["client"]["metrics"]
    assert all("referring_domains_non_spam" in p["metrics"] for p in result.document["competitors"])
    rows = support.exact_rows(source)
    assert [row.measured_units for row in rows] == [17, 0, 31, 31, 31]
    assert [row.failed for row in rows] == [False, True, False, False, False]
    assert rows[1].status_code == status
    assert rows[1].requested_rows == rows[1].returned_rows == rows[1].modeled_units == 0
    assert transport.calls == [(support.CLIENT, 0), (support.CLIENT, 1), *((host, 0) for host in support.RIVALS)]
    support.assert_cumulative_accounting(source)


@pytest.mark.parametrize("status", [400, 404, 429, 500])
def test_bridge_parallel_optional_refusal_does_not_abort_siblings(monkeypatch, tmp_path, status):
    """Combined tree: parallel optional refusal does not abort sibling workers."""
    finished, failures, _order = settlement.observe_exact_workers(monkeypatch)
    entered = Barrier(4)

    def first(index):
        entered.wait(timeout=5)
        if index:
            assert finished[0].wait(timeout=5)
        return support.response(["spam.example"], units=11 + index)

    scripts = {
        host: [lambda index=index: first(index), support.response(units=31 + index)]
        for index, host in enumerate(HOSTS)
    }
    scripts[HOSTS[0]][1] = support.response(status=status, body={"error": "optional"})
    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)

    assert result.ok and result.document is not None and failures == {}
    assert len(transport.calls) == 8
    assert [row.measured_units for row in support.exact_rows(source)] == [11, 0, 12, 32, 13, 33, 14, 34]
    assert "referring_domains_non_spam" not in result.document["client"]["metrics"]
    assert all("referring_domains_non_spam" in p["metrics"] for p in result.document["competitors"])
    support.assert_cumulative_accounting(source)


def test_f4_pause_error_text_on_401_prevents_sibling_new_request(monkeypatch, tmp_path):
    """F4 regression: 401 signals abort BEFORE error text construction so siblings issue no new requests."""
    _finished, _failures, _order = settlement.observe_exact_workers(monkeypatch)
    entered = Barrier(4)
    error_text_entered = Event()
    sibling_attempted_second_call = Event()

    original_error_text = ahrefs._error_text

    def pausing_error_text(resp):
        if getattr(resp, "status_code", 0) == 401:
            error_text_entered.set()
            # Give sibling time to attempt another request while we are inside error_text
            sibling_attempted_second_call.wait(timeout=0.1)
        return original_error_text(resp)

    monkeypatch.setattr(ahrefs, "_error_text", pausing_error_text)

    # Worker 0 receives 401 immediately
    # Workers 1, 2, 3 return first page with spam, then would request page 2
    def client_call():
        entered.wait(timeout=5)
        return support.response(status=401, body={"error": "systemic credentials failure"})

    def sibling_call(index):
        entered.wait(timeout=5)
        # Wait until worker 0 has hit 401 and entered error_text construction
        assert error_text_entered.wait(timeout=5)
        sibling_attempted_second_call.set()
        # Returns 1 spam domain, meaning exact reader will attempt a second page if not cancelled!
        return support.response(["spam.example"], units=20 + index)

    second_page_issued = []

    def sibling_second_call(host):
        second_page_issued.append(host)
        return support.response(units=50)

    scripts = {
        HOSTS[0]: [client_call],
        HOSTS[1]: [lambda: sibling_call(1), lambda: sibling_second_call(HOSTS[1])],
        HOSTS[2]: [lambda: sibling_call(2), lambda: sibling_second_call(HOSTS[2])],
        HOSTS[3]: [lambda: sibling_call(3), lambda: sibling_second_call(HOSTS[3])],
    }

    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_CREDENTIALS
    assert second_page_issued == [], "no sibling may issue a new exact request after 401 abort signal"
    assert not (tmp_path / "raw.json").exists()


def test_f4_pause_timeout_prevents_sibling_new_request(monkeypatch, tmp_path):
    """F4 regression: network timeout signals abort BEFORE raising so siblings issue no new requests."""
    _finished, _failures, _order = settlement.observe_exact_workers(monkeypatch)
    entered = Barrier(4)
    timeout_entered = Event()
    sibling_attempted_second_call = Event()

    original_abort = ahrefs.AhrefsSource._abort_collection_wave

    def pausing_abort(self, reason=None):
        original_abort(self, reason)
        if reason == "network_exhausted":
            timeout_entered.set()
            sibling_attempted_second_call.wait(timeout=0.1)

    monkeypatch.setattr(ahrefs.AhrefsSource, "_abort_collection_wave", pausing_abort)

    def client_call():
        entered.wait(timeout=5)
        raise TimeoutError("network connection timed out")

    def sibling_call(index):
        entered.wait(timeout=5)
        assert timeout_entered.wait(timeout=5)
        sibling_attempted_second_call.set()
        return support.response(["spam.example"], units=20 + index)

    second_page_issued = []

    def sibling_second_call(host):
        second_page_issued.append(host)
        return support.response(units=50)

    scripts = {
        HOSTS[0]: [client_call],
        HOSTS[1]: [lambda: sibling_call(1), lambda: sibling_second_call(HOSTS[1])],
        HOSTS[2]: [lambda: sibling_call(2), lambda: sibling_second_call(HOSTS[2])],
        HOSTS[3]: [lambda: sibling_call(3), lambda: sibling_second_call(HOSTS[3])],
    }

    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_INCOMPLETE
    assert second_page_issued == [], "no sibling may issue a new exact request after timeout abort signal"
    assert not (tmp_path / "raw.json").exists()


def test_parent_cancellation_during_optional_refusal_stops_next_request(monkeypatch, tmp_path):
    """Parent/generic cancellation set during optional refusal stops next request and is not success."""
    signal = Event()
    original_record = ahrefs.AhrefsSource._record_exact_nonspam_refusal

    def record_and_cancel(self, status):
        original_record(self, status)
        signal.set()

    monkeypatch.setattr(ahrefs.AhrefsSource, "_record_exact_nonspam_refusal", record_and_cancel)

    transport = support.ScriptedTransport({
        support.CLIENT: [
            support.response(["spam.example"], units=17),
            support.response(status=404, body={"error": "not found"}),
        ]
    })
    source = support.new_source(transport)

    with concurrent_cancellation(signal):
        result = support.run_collect(source, tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_INCOMPLETE
    assert not (tmp_path / "raw.json").exists()


def test_f5_generator_yielding_custom_capture_serial(tmp_path):
    """F5: generator-yielding custom capture in serial mode materializes and commits every row."""
    class GeneratorCaptureSource(ahrefs.AhrefsSource):
        @contextmanager
        def _capture_collection_telemetry(self):
            def row_generator():
                for row in self.ledger:
                    yield row
            yield row_generator()

    transport = support.ScriptedTransport({})
    source = GeneratorCaptureSource(
        transport=transport, api_key=support.DUMMY_API_KEY, retries=0,
        sleep=lambda _s: None, today=support.DAY,
        row_limits=ahrefs.RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )
    result = support.run_collect(source, tmp_path)
    assert result.ok and result.document is not None
    exact_metrics = [p["metrics"].get("referring_domains_non_spam") for p in result.document["competitors"]]
    assert all(m is not None for m in exact_metrics)


def test_f5_generator_yielding_custom_capture_parallel(monkeypatch, tmp_path):
    """F5: generator-yielding custom capture in parallel mode materializes and commits every row."""
    class GeneratorCaptureSource(ahrefs.AhrefsSource):
        @contextmanager
        def _capture_collection_telemetry(self):
            def row_generator():
                for row in self.ledger:
                    yield row
            yield row_generator()

    scripts = {
        host: [support.response(units=31 + index)]
        for index, host in enumerate(HOSTS)
    }
    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = GeneratorCaptureSource(
        transport=transport, api_key=support.DUMMY_API_KEY, retries=0,
        sleep=lambda _s: None, today=support.DAY,
        row_limits=ahrefs.RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )
    result = support.run_collect(source, tmp_path)
    assert result.ok and result.document is not None
    assert all("referring_domains_non_spam" in p["metrics"] for p in result.document["competitors"])


def test_f5_generator_error_handling_in_capture_journal():
    """F5: generator error during snapshot iteration records failure or secondary note."""
    # Case 1: journal.error is None -> snapshot error recorded via remember_failure
    journal = ExactJournal()
    abort = Event()

    record = ahrefs.RequestTelemetry(
        endpoint="exact_non_spam_refdomains",
        requested_rows=1,
        returned_rows=1,
        per_row_units=1,
        planned_upper_units=17,
        measured_units=17,
    )

    def failing_generator():
        yield record
        raise ValueError("generator iteration failed")

    class FailingSource:
        def __init__(self) -> None:
            self.measured_units = 17
            self.paid_calls = 1

        @contextmanager
        def _capture_collection_telemetry(self):
            yield failing_generator()

    source = FailingSource()
    with pytest.raises(ValueError, match="generator iteration failed"):
        with capture_journal(source, journal, abort):
            pass

    assert journal.settled is True
    # Before repair: PR 67 erroneously codified telemetry erasure upon generator exception:
    #   assert journal.telemetry == ()
    # After repair: snapshot iteration incrementally preserves all yielded telemetry records,
    # preventing loss of observations from accounting/ledger when iteration fails midway.
    assert len(journal.telemetry) == 1
    assert journal.telemetry[0].measured_units == 17
    assert source.measured_units == 17
    assert source.paid_calls == 1
    assert isinstance(journal.error, ValueError)
    assert abort.is_set()

    # Case 2: journal.error is not None -> secondary note attached, primary preserved
    journal2 = ExactJournal()
    abort2 = Event()
    primary = RuntimeError("primary worker failure")
    source2 = FailingSource()

    with pytest.raises(RuntimeError, match="primary worker failure"):
        with capture_journal(source2, journal2, abort2):
            raise primary

    assert journal2.settled is True
    # Before repair: assert journal2.telemetry == ()
    # After repair: prefix preservation retains yielded records even when primary worker failed
    assert len(journal2.telemetry) == 1
    assert journal2.telemetry[0].measured_units == 17
    assert source2.measured_units == 17
    assert source2.paid_calls == 1
    assert journal2.error is primary
    notes = getattr(primary, "__notes__", [])
    assert any("exact-G telemetry snapshot failed" in str(n) for n in notes)


def test_f6_f7_alignment_returns_typed_failed_incomplete(monkeypatch, tmp_path):
    """F6 & F7: pre-set parent/aux/generic cancellation and deadline return typed FAILED incomplete CollectResult."""
    # Test F6: Pre-set generic cancellation
    signal = Event()
    signal.set()
    transport = support.ScriptedTransport({})
    source = support.new_source(transport)

    with concurrent_cancellation(signal):
        result = support.run_collect(source, tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_INCOMPLETE

    # Test F7: Deadline exceeded during exact phase
    transport_dl = support.ScriptedTransport({})
    transport_dl.supports_concurrent_requests = True
    source_dl = support.new_source(transport_dl)
    now = [0.0]
    deadline = RunDeadline(duration=300, clock=lambda: now[0])

    def timing_out_map(function, items, **kwargs):
        result = ordered_parallel_map(function, items, **kwargs)
        if kwargs.get("thread_name_prefix") == "ahrefs-exact":
            now[0] = 300.0  # Cross deadline
        return result

    monkeypatch.setattr(engine, "_ordered_parallel_map", timing_out_map)

    with activate_run_deadline(deadline):
        result_dl = support.run_collect(source_dl, tmp_path)

    assert result_dl.status is ResultStatus.FAILED
    assert result_dl.failure == FAILURE_INCOMPLETE
