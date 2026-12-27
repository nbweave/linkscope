"""Lane A: Comprehensive abort lifecycle, hook compatibility, and cancellation tests.

Covers F1 (hook compatibility), F2 (terminal formatting window),
F6 (coordinator submission failure cancellation), and F7 (generic cancellation
at paid request boundary).
"""

from __future__ import annotations

import socket
from datetime import date
from threading import Barrier, Event, Lock
from typing import Any

import pytest

from linkscope.budget.units import RowLimits
from linkscope.pipeline.concurrency import (
    ConcurrentWorkCancelled,
    check_concurrent_cancellation,
    concurrent_cancellation,
    ordered_parallel_map,
)
from linkscope.pipeline.status import ResultStatus
from linkscope.sources import ahrefs
from linkscope.sources.base import SourceHttpError, SourceTimeout
from tests import test_d02_exact_failure_telemetry as support
from tests import test_d02_exact_parallel_settlement as settlement
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    TransportResponse,
)


def deny_network(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("Network access forbidden in offline tests")


@pytest.fixture(autouse=True)
def offline_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(ahrefs, "HttpxTransport", deny_network)


class TrackingTransport:
    """Mock transport tracking call counts and returning pre-set responses/exceptions."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, Any]] = []
        self.lock = Lock()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        headers: Any = None,
        timeout: Any = None,
    ) -> Any:
        with self.lock:
            self.calls.append((method, path, params))
            if not self.responses:
                return TransportResponse(200, {"domain_rating": {"domain_rating": 50.0}})
            resp = self.responses.pop(0)
        if callable(resp):
            resp = resp()
        if isinstance(resp, BaseException):
            raise resp
        return resp


# -----------------------------------------------------------------------------
# F1: Hook compatibility tests
# -----------------------------------------------------------------------------


class LegacyNoArgSource(ahrefs.AhrefsSource):
    """Legacy subclass implementing no-arg _abort_collection_wave(self)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.abort_calls = 0

    def _abort_collection_wave(self) -> None:
        self.abort_calls += 1


class ReasonAwareSource(ahrefs.AhrefsSource):
    """Reason-aware subclass capturing reason arguments."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reasons: list[str | None] = []

    def _abort_collection_wave(self, reason: str | None = None) -> None:
        self.reasons.append(reason)


class KwargsSource(ahrefs.AhrefsSource):
    """Subclass with **kwargs in hook signature."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.kwargs_list: list[dict[str, Any]] = []

    def _abort_collection_wave(self, **kwargs: Any) -> None:
        self.kwargs_list.append(kwargs)


class InternalTypeErrorSource(ahrefs.AhrefsSource):
    """Subclass whose hook raises TypeError internally."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hook_calls = 0

    def _abort_collection_wave(self, reason: str | None = None) -> None:
        self.hook_calls += 1
        raise TypeError("hook internal logic bug")


class LegacyInternalTypeErrorSource(ahrefs.AhrefsSource):
    """Legacy no-arg subclass whose hook raises TypeError internally."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hook_calls = 0

    def _abort_collection_wave(self) -> None:
        self.hook_calls += 1
        raise TypeError("legacy hook internal logic bug")


@pytest.mark.parametrize("status,expected_exc", [
    (401, SourceHttpError),
    (403, SourceHttpError),
    (429, SourceHttpError),
    (500, SourceHttpError),
])
def test_legacy_noarg_abort_hook_called_once_for_http_statuses(status: int, expected_exc: type[Exception]) -> None:
    """Subclass with legacy no-arg _abort_collection_wave(self) called once for 401, 403, 429, 500."""
    transport = TrackingTransport([
        TransportResponse(status, {"error": f"failure {status}"}),
    ])
    source = LegacyNoArgSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(expected_exc):
        source.domain_rating("client.example")

    assert source.abort_calls == 1


def test_legacy_noarg_abort_hook_called_once_for_network_timeout() -> None:
    """Subclass with legacy no-arg _abort_collection_wave(self) called once for network timeout."""
    transport = TrackingTransport([
        TimeoutError("connection timed out"),
    ])
    source = LegacyNoArgSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(SourceTimeout):
        source.domain_rating("client.example")

    assert source.abort_calls == 1


def test_legacy_noarg_abort_hook_called_once_after_retries_exhausted() -> None:
    """Subclass with legacy no-arg hook called only once on terminal retry attempt."""
    transport = TrackingTransport([
        TransportResponse(500, {"error": "transient 1"}),
        TransportResponse(500, {"error": "transient 2"}),
        TransportResponse(500, {"error": "terminal 3"}),
    ])
    source = LegacyNoArgSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(SourceHttpError):
        source.domain_rating("client.example")

    assert len(transport.calls) == 3
    assert source.abort_calls == 1


@pytest.mark.parametrize("status,expected_reason", [
    (401, "credentials"),
    (403, "credentials"),
    (429, "http_retry_exhausted"),
    (500, "http_retry_exhausted"),
])
def test_reason_aware_hook_receives_exact_reason_string(status: int, expected_reason: str) -> None:
    """Reason-aware hook receives exact reason string for credentials and retry exhaustion."""
    transport = TrackingTransport([
        TransportResponse(status, {"error": f"failure {status}"}),
    ])
    source = ReasonAwareSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(SourceHttpError):
        source.domain_rating("client.example")

    assert source.reasons == [expected_reason]


def test_reason_aware_hook_receives_network_exhausted_reason() -> None:
    """Reason-aware hook receives 'network_exhausted' on terminal timeout."""
    transport = TrackingTransport([
        TimeoutError("socket timeout"),
    ])
    source = ReasonAwareSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(SourceTimeout):
        source.domain_rating("client.example")

    assert source.reasons == ["network_exhausted"]


def test_kwargs_hook_receives_reason() -> None:
    """Hook taking **kwargs receives reason parameter."""
    transport = TrackingTransport([
        TransportResponse(401, {"error": "unauthorized"}),
    ])
    source = KwargsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(SourceHttpError):
        source.domain_rating("client.example")

    assert source.kwargs_list == [{"reason": "credentials"}]


def test_monkeypatched_noarg_hook_works() -> None:
    """Monkeypatched no-arg hook executes without TypeError."""
    transport = TrackingTransport([
        TransportResponse(401, {"error": "unauthorized"}),
    ])
    source = ahrefs.AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )
    calls: list[bool] = []
    source._abort_collection_wave = lambda: calls.append(True)  # type: ignore[assignment]

    with pytest.raises(SourceHttpError):
        source.domain_rating("client.example")

    assert len(calls) == 1


def test_monkeypatched_reason_aware_hook_works() -> None:
    """Monkeypatched reason-aware lambda receives reason string."""
    transport = TrackingTransport([
        TransportResponse(401, {"error": "unauthorized"}),
    ])
    source = ahrefs.AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )
    reasons: list[str] = []
    source._abort_collection_wave = lambda reason: reasons.append(reason)  # type: ignore[assignment]

    with pytest.raises(SourceHttpError):
        source.domain_rating("client.example")

    assert reasons == ["credentials"]


def test_hook_internal_typeerror_propagates_without_retry() -> None:
    """Hook internal TypeError propagates directly without retry or masking."""
    transport = TrackingTransport([
        TransportResponse(401, {"error": "unauthorized"}),
    ])
    source = InternalTypeErrorSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(TypeError, match="hook internal logic bug"):
        source.domain_rating("client.example")

    assert source.hook_calls == 1


def test_legacy_hook_internal_typeerror_propagates_without_retry() -> None:
    """Legacy no-arg hook internal TypeError propagates directly without retry."""
    transport = TrackingTransport([
        TransportResponse(401, {"error": "unauthorized"}),
    ])
    source = LegacyInternalTypeErrorSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with pytest.raises(TypeError, match="legacy hook internal logic bug"):
        source.domain_rating("client.example")

    assert source.hook_calls == 1


# -----------------------------------------------------------------------------
# F2: Terminal formatting window tests
# -----------------------------------------------------------------------------


def test_slow_error_text_formatting_on_retryable_status_prevents_sibling_page2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow error text formatting on terminal retryable status signals abort before page 2."""
    formatting_entered = Event()
    sibling_attempted_page2 = Event()
    sibling_cancelled = Event()

    original_error_text = ahrefs._error_text

    def pausing_error_text(resp: Any) -> str:
        if getattr(resp, "status_code", 0) in (429, 500):
            formatting_entered.set()
            sibling_attempted_page2.wait(timeout=0.2)
        return str(original_error_text(resp))

    monkeypatch.setattr(ahrefs, "_error_text", pausing_error_text)

    class MockConcurrentTransport:
        supports_concurrent_requests = True

        def __init__(self) -> None:
            self.page2_called = False

        def request(
            self,
            method: str,
            path: str,
            *,
            params: Any = None,
            headers: Any = None,
            timeout: Any = None,
        ) -> Any:
            if "page=2" in str(params):
                self.page2_called = True
                return TransportResponse(200, {})
            if "fail" in str(params):
                return TransportResponse(429, {"error": "rate limit exhausted"})
            return TransportResponse(200, {})

    transport = MockConcurrentTransport()
    source = ahrefs.AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    barrier = Barrier(2)
    wave_event = Event()

    from concurrent.futures import ThreadPoolExecutor
    from linkscope.pipeline.concurrency import submit_with_context

    def worker_0(item: int) -> None:
        barrier.wait(timeout=5)
        with pytest.raises(SourceHttpError):
            source._request("/target-0", {"fail": True}, cost_key=None, rows=1)

    def worker_1(item: int) -> None:
        barrier.wait(timeout=5)
        assert formatting_entered.wait(timeout=5)
        sibling_attempted_page2.set()
        with pytest.raises(ConcurrentWorkCancelled):
            source._request("/target-1", {"page=2": True}, cost_key=None, rows=1)
        sibling_cancelled.set()

    with source._collection_abort_scope(wave_event):
        with ThreadPoolExecutor(max_workers=2) as executor:
            f0 = submit_with_context(executor, worker_0, 0)
            f1 = submit_with_context(executor, worker_1, 1)
            f0.result()
            f1.result()

    assert sibling_cancelled.is_set(), "sibling worker must be cancelled by early abort signal"
    assert not transport.page2_called, "page 2 must not be issued during slow error formatting"


def test_slow_timeout_formatting_prevents_sibling_page2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Slow exception str formatting on terminal timeout signals abort before page 2."""
    _finished, _failures, _order = settlement.observe_exact_workers(monkeypatch)
    entered = Barrier(4)
    formatting_entered = Event()
    sibling_attempted_call = Event()

    class SlowStringTimeoutError(TimeoutError):
        def __str__(self) -> str:
            formatting_entered.set()
            sibling_attempted_call.wait(timeout=0.1)
            return "slow formatting timeout error"

    def client_call() -> Any:
        entered.wait(timeout=5)
        raise SlowStringTimeoutError("timed out")

    def sibling_call(index: int) -> Any:
        entered.wait(timeout=5)
        assert formatting_entered.wait(timeout=5)
        sibling_attempted_call.set()
        return support.response(["spam.example"], units=20 + index)

    second_page_issued: list[str] = []

    def sibling_second_call(host: str) -> Any:
        second_page_issued.append(host)
        return support.response(units=50)

    hosts = (support.CLIENT, *support.RIVALS)
    scripts = {
        hosts[0]: [client_call],
        hosts[1]: [lambda: sibling_call(1), lambda: sibling_second_call(hosts[1])],
        hosts[2]: [lambda: sibling_call(2), lambda: sibling_second_call(hosts[2])],
        hosts[3]: [lambda: sibling_call(3), lambda: sibling_second_call(hosts[3])],
    }

    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)

    assert result.status is ResultStatus.FAILED
    assert second_page_issued == [], "sibling must not issue page 2 after terminal timeout abort"


def test_optional_exact_http_500_does_not_abort_wave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Optional exact HTTP 500 delegates to abort_with_reason and does not abort wave."""
    hosts = (support.CLIENT, *support.RIVALS)
    scripts = {
        hosts[0]: [
            support.response(["spam.example"], units=10),
            support.response(status=500, body={"error": "server error"}),
        ],
        hosts[1]: [support.response(units=21)],
        hosts[2]: [support.response(units=22)],
        hosts[3]: [support.response(units=23)],
    }

    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True

    # Use legacy subclass to prove that _signal_abort avoids tripping blind legacy abort!
    source = LegacyNoArgSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=support.DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )

    result = support.run_collect(source, tmp_path)

    assert result.ok and result.document is not None
    assert "referring_domains_non_spam" not in result.document["client"]["metrics"]
    assert all("referring_domains_non_spam" in p["metrics"] for p in result.document["competitors"])
    # Legacy hook was NOT called because _signal_abort delegated http_retry_exhausted to abort_with_reason
    assert source.abort_calls == 0


# -----------------------------------------------------------------------------
# F6: Coordinator submission failure cancellation tests
# -----------------------------------------------------------------------------


def test_nested_concurrent_cancellation_scopes() -> None:
    """Nested scopes in _CANCEL_EVENT: check_concurrent_cancellation checks all active events."""
    event1 = Event()
    event2 = Event()

    check_concurrent_cancellation()  # empty default does not raise

    with concurrent_cancellation(event1):
        check_concurrent_cancellation()

        with concurrent_cancellation(event2):
            check_concurrent_cancellation()

            event1.set()
            with pytest.raises(ConcurrentWorkCancelled):
                check_concurrent_cancellation()
            event1.clear()

            check_concurrent_cancellation()

            event2.set()
            with pytest.raises(ConcurrentWorkCancelled):
                check_concurrent_cancellation()

        # After exiting event2 scope, event2 being set no longer affects check
        check_concurrent_cancellation()


def test_ordered_parallel_map_submission_runtime_error_signals_workers() -> None:
    """On executor submission failure (RuntimeError), local_abort is set before shutdown/wait."""
    worker_started = Event()
    worker_cancelled_caught = Event()

    def worker(item: int) -> int:
        if item == 0:
            worker_started.set()
            for _ in range(50):
                try:
                    check_concurrent_cancellation()
                except ConcurrentWorkCancelled:
                    worker_cancelled_caught.set()
                    raise
                Event().wait(0.01)
        return item * 2

    # Monkeypatch submit_with_context to fail on item 1
    import linkscope.pipeline.concurrency as conc
    original_submit = conc.submit_with_context
    submit_call_count = 0

    def failing_submit(executor: Any, function: Any, /, *args: Any, **kwargs: Any) -> Any:
        nonlocal submit_call_count
        submit_call_count += 1
        if submit_call_count == 2:
            assert worker_started.wait(timeout=5)
            raise RuntimeError("thread pool submission failed: resource exhausted")
        return original_submit(executor, function, *args, **kwargs)

    conc_module = conc
    conc_module.submit_with_context = failing_submit  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError, match="resource exhausted"):
            ordered_parallel_map(worker, [0, 1], max_workers=2, thread_name_prefix="test-submit-fail")
    finally:
        conc_module.submit_with_context = original_submit

    assert worker_cancelled_caught.is_set(), "running worker must be cancelled by local_abort before shutdown"


def test_ordered_parallel_map_keyboard_interrupt_signals_workers() -> None:
    """KeyboardInterrupt during submission signals running workers via local_abort."""
    worker_started = Event()
    worker_cancelled_caught = Event()

    def worker(item: int) -> int:
        if item == 0:
            worker_started.set()
            for _ in range(50):
                try:
                    check_concurrent_cancellation()
                except ConcurrentWorkCancelled:
                    worker_cancelled_caught.set()
                    raise
                Event().wait(0.01)
        return item

    import linkscope.pipeline.concurrency as conc
    original_submit = conc.submit_with_context
    submit_call_count = 0

    def interrupt_submit(executor: Any, function: Any, /, *args: Any, **kwargs: Any) -> Any:
        nonlocal submit_call_count
        submit_call_count += 1
        if submit_call_count == 2:
            assert worker_started.wait(timeout=5)
            raise KeyboardInterrupt()
        return original_submit(executor, function, *args, **kwargs)

    conc_module = conc
    conc_module.submit_with_context = interrupt_submit  # type: ignore[assignment]
    try:
        with pytest.raises(KeyboardInterrupt):
            ordered_parallel_map(worker, [0, 1], max_workers=2, thread_name_prefix="test-interrupt-fail")
    finally:
        conc_module.submit_with_context = original_submit

    assert worker_cancelled_caught.is_set(), "running worker must receive cancellation before shutdown on KeyboardInterrupt"


def test_ordered_parallel_map_gathering_failure_signals_remaining_workers() -> None:
    """Exception during future gathering signals local_abort to remaining workers."""
    worker_1_started = Event()
    worker_1_cancelled = Event()

    def worker(item: int) -> int:
        if item == 0:
            assert worker_1_started.wait(timeout=5)
            raise ValueError("item 0 failed")
        else:
            worker_1_started.set()
            for _ in range(50):
                try:
                    check_concurrent_cancellation()
                except ConcurrentWorkCancelled:
                    worker_1_cancelled.set()
                    raise
                Event().wait(0.01)
            return item

    with pytest.raises(ValueError, match="item 0 failed"):
        ordered_parallel_map(worker, [0, 1], max_workers=2, thread_name_prefix="test-gather-fail")

    assert worker_1_cancelled.is_set(), "sibling worker must be cancelled on gathering failure"


# -----------------------------------------------------------------------------
# F7: Generic cancellation at paid request boundary tests
# -----------------------------------------------------------------------------


def test_preset_generic_cancellation_stops_paid_calls_budget_zero() -> None:
    """Preset generic cancellation stops paid calls even with exact budget=0 and no IO."""
    transport = TrackingTransport([])
    source = ahrefs.AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=0,
    )

    cancel_signal = Event()
    cancel_signal.set()

    with concurrent_cancellation(cancel_signal):
        with pytest.raises(ConcurrentWorkCancelled, match="cancelled by coordinator"):
            source.domain_rating("client.example")

    assert len(transport.calls) == 0, "no transport IO may occur after cancellation"


def test_preset_generic_cancellation_stops_plain_subject_requests() -> None:
    """Preset generic cancellation stops plain subject requests (e.g. metrics, keywords)."""
    transport = TrackingTransport([])
    source = ahrefs.AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=0,
    )

    cancel_signal = Event()
    cancel_signal.set()

    with concurrent_cancellation(cancel_signal):
        with pytest.raises(ConcurrentWorkCancelled):
            source.organic_metrics("client.example")

        with pytest.raises(ConcurrentWorkCancelled):
            source.organic_keywords("client.example", country="us", limit=10)

    assert len(transport.calls) == 0, "no transport IO should happen on cancelled requests"


def test_generic_cancellation_during_retry_prevents_subsequent_attempts() -> None:
    """Cancellation set during retry wait halts before next transport attempt."""
    cancel_signal = Event()

    def first_call_fails() -> Any:
        cancel_signal.set()
        return TransportResponse(500, {"error": "transient failure"})

    transport = TrackingTransport([
        first_call_fails,
        TransportResponse(200, {"domain_rating": {"domain_rating": 60.0}}),
    ])

    source = ahrefs.AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _s: None,
        today=date(2026, 9, 13),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
    )

    with concurrent_cancellation(cancel_signal):
        with pytest.raises(ConcurrentWorkCancelled):
            source.domain_rating("client.example")

    assert len(transport.calls) == 1, "only 1 attempt should occur; retry attempt blocked by cancellation"
