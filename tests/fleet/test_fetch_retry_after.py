# -*- coding: utf-8 -*-
"""Authoritative RFC 9110 Retry-After header and retry tests for linkscope.fetch."""

from __future__ import annotations

import datetime
from threading import Event
from typing import Any

import pytest

import linkscope.fetch as fetch_module
from linkscope.fetch import (
    PageResponse,
    _parse_retry_after,
    _retry_pause,
    fetch_with_retry,
)
from linkscope.pipeline.concurrency import (
    ConcurrentWorkCancelled,
    concurrent_cancellation,
)
from linkscope.pipeline.deadline import (
    RunDeadline,
    activate_run_deadline,
    local_deadline,
)
from tests.offline_ahrefs import block_sockets


class SequenceTransport:
    """Return or raise scripted values while recording requested URLs."""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.calls: list[str] = []

    def fetch(self, url: str) -> Any:
        self.calls.append(url)
        if not self.steps:
            return PageResponse(status_code=404, url=url)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture(autouse=True)
def _offline_guard() -> None:
    with block_sockets():
        yield


# ---------------------------------------------------------------------------
# Unit tests for _parse_retry_after and _retry_pause
# ---------------------------------------------------------------------------


def test_parse_retry_after_delay_seconds() -> None:
    assert _parse_retry_after("5", default=1.0) == 5.0
    assert _parse_retry_after("0", default=1.0) == 0.0
    assert _parse_retry_after("2.5", default=1.0) == 2.5
    assert _parse_retry_after("  10  ", default=1.0) == 10.0


def test_parse_retry_after_http_date_formats() -> None:
    # Anchor reference time: 2026-08-27T12:00:00Z (timestamp: 1787832000.0)
    ref_dt = datetime.datetime(2026, 8, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
    ref_ts = ref_dt.timestamp()

    # 1. IMF-fixdate: 30 seconds into the future
    imf = "Thu, 27 Aug 2026 12:00:30 GMT"
    assert _parse_retry_after(imf, default=1.0, now=ref_ts) == pytest.approx(30.0)

    # 2. RFC 850 date: 60 seconds into the future
    rfc850 = "Thursday, 27-Aug-26 12:01:00 GMT"
    assert _parse_retry_after(rfc850, default=1.0, now=ref_ts) == pytest.approx(60.0)

    # 3. ANSI C asctime: 15 seconds into the future
    asctime = "Thu Aug 27 12:00:15 2026"
    assert _parse_retry_after(asctime, default=1.0, now=ref_ts) == pytest.approx(15.0)


def test_parse_retry_after_past_http_date_becomes_zero() -> None:
    ref_dt = datetime.datetime(2026, 8, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
    ref_ts = ref_dt.timestamp()

    past_date = "Wed, 21 Oct 2015 07:28:00 GMT"
    assert _parse_retry_after(past_date, default=2.0, now=ref_ts) == 0.0


def test_parse_retry_after_malformed_and_edge_values_fallback_to_default() -> None:
    default_val = 3.0
    for invalid in (
        "",
        "   ",
        "invalid",
        "five seconds",
        "NaN",
        "nan",
        "inf",
        "+inf",
        "-inf",
        "Infinity",
        "-Infinity",
        "-1",
        "-5.0",
        "99999-99-99",
    ):
        assert _parse_retry_after(invalid, default=default_val) == default_val

    assert _parse_retry_after(None, default=default_val) == default_val


def test_retry_pause_applicable_only_to_429_and_503() -> None:
    # 429 and 503 respect Retry-After
    resp_429 = PageResponse(status_code=429, headers={"Retry-After": "7"})
    assert _retry_pause(resp_429, default=1.0) == 7.0

    resp_503 = PageResponse(status_code=503, headers={"Retry-After": "8"})
    assert _retry_pause(resp_503, default=1.0) == 8.0

    # 500, 502, 504 ignore Retry-After and use source default
    for code in (500, 502, 504):
        resp = PageResponse(status_code=code, headers={"Retry-After": "10"})
        assert _retry_pause(resp, default=2.0) == 2.0

    # Non-retryable or None responses use default
    assert _retry_pause(None, default=2.0) == 2.0
    assert (
        _retry_pause(PageResponse(status_code=200, headers={"Retry-After": "10"}), default=2.0)
        == 2.0
    )
    assert (
        _retry_pause(PageResponse(status_code=404, headers={"Retry-After": "10"}), default=2.0)
        == 2.0
    )


def test_retry_pause_case_insensitive_header_lookup() -> None:
    for header_name in ("retry-after", "Retry-After", "RETRY-AFTER", "ReTrY-AfTeR"):
        resp = PageResponse(status_code=429, headers={header_name: "4.5"})
        assert _retry_pause(resp, default=1.0) == 4.5


# ---------------------------------------------------------------------------
# Integration tests for fetch_with_retry
# ---------------------------------------------------------------------------


def test_fetch_with_retry_429_delay_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

    transport = SequenceTransport(
        PageResponse(status_code=429, headers={"Retry-After": "4"}),
        PageResponse(status_code=200, body="ok"),
    )

    response = fetch_with_retry(
        transport,
        "https://example.test",
        retries=1,
        pause_seconds=1.0,
    )

    assert response is not None and response.status_code == 200
    assert transport.calls == ["https://example.test", "https://example.test"]
    assert pauses == [4.0]


def test_fetch_with_retry_503_delay_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

    transport = SequenceTransport(
        PageResponse(status_code=503, headers={"Retry-After": "6"}),
        PageResponse(status_code=200, body="ok"),
    )

    response = fetch_with_retry(
        transport,
        "https://example.test",
        retries=1,
        pause_seconds=2.0,
    )

    assert response is not None and response.status_code == 200
    assert transport.calls == ["https://example.test", "https://example.test"]
    assert pauses == [6.0]


def test_fetch_with_retry_http_date_future(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

    ref_dt = datetime.datetime(2026, 8, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr(fetch_module.time, "time", lambda: ref_dt.timestamp())

    future_http_date = "Thu, 27 Aug 2026 12:00:08 GMT"
    transport = SequenceTransport(
        PageResponse(status_code=429, headers={"Retry-After": future_http_date}),
        PageResponse(status_code=200, body="ok"),
    )

    response = fetch_with_retry(
        transport,
        "https://example.test",
        retries=1,
        pause_seconds=1.0,
    )

    assert response is not None and response.status_code == 200
    assert pauses == [8.0]


def test_fetch_with_retry_http_date_past(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

    ref_dt = datetime.datetime(2026, 8, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr(fetch_module.time, "time", lambda: ref_dt.timestamp())

    past_http_date = "Wed, 21 Oct 2015 07:28:00 GMT"
    transport = SequenceTransport(
        PageResponse(status_code=503, headers={"Retry-After": past_http_date}),
        PageResponse(status_code=200, body="ok"),
    )

    response = fetch_with_retry(
        transport,
        "https://example.test",
        retries=1,
        pause_seconds=2.0,
    )

    assert response is not None and response.status_code == 200
    # Pause is 0.0s, so time.sleep is not called
    assert pauses == []
    assert len(transport.calls) == 2


def test_fetch_with_retry_500_502_504_uses_source_default_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for status in (500, 502, 504):
        pauses: list[float] = []
        monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

        transport = SequenceTransport(
            PageResponse(status_code=status, headers={"Retry-After": "99"}),
            PageResponse(status_code=200, body="recovered"),
        )

        response = fetch_with_retry(
            transport,
            "https://example.test",
            retries=1,
            pause_seconds=2.5,
        )

        assert response is not None and response.status_code == 200
        assert pauses == [2.5]


def test_fetch_with_retry_malformed_header_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_header in ("bad", "-10", "NaN", "inf", ""):
        pauses: list[float] = []
        monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

        transport = SequenceTransport(
            PageResponse(status_code=429, headers={"Retry-After": bad_header}),
            PageResponse(status_code=200, body="ok"),
        )

        response = fetch_with_retry(
            transport,
            "https://example.test",
            retries=1,
            pause_seconds=1.5,
        )

        assert response is not None and response.status_code == 200
        assert pauses == [1.5]


def test_fetch_with_retry_oversized_pause_aborts_retry_within_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(fetch_module.time, "sleep", pauses.append)

    # 429 requests 50 seconds wait, but local deadline has only 10 seconds remaining
    transport = SequenceTransport(
        PageResponse(status_code=429, headers={"Retry-After": "50"}),
        PageResponse(status_code=200, body="never reached"),
    )

    with activate_run_deadline(RunDeadline(duration=300)), local_deadline("test_scope", 10):
        response = fetch_with_retry(
            transport,
            "https://example.test",
            retries=1,
            pause_seconds=1.0,
        )

    # When pause cannot fit remaining deadline, return last response immediately without sleeping
    assert response is not None and response.status_code == 429
    assert pauses == []
    assert len(transport.calls) == 1


def test_fetch_with_retry_exhausted_retries_returns_last_page_response() -> None:
    transport = SequenceTransport(
        PageResponse(status_code=429, headers={"Retry-After": "0"}, body="rate limited"),
        PageResponse(status_code=429, headers={"Retry-After": "0"}, body="still rate limited"),
    )

    response = fetch_with_retry(
        transport,
        "https://example.test",
        retries=1,
        pause_seconds=0.0,
    )

    assert response is not None
    assert response.status_code == 429
    assert response.body == "still rate limited"
    assert len(transport.calls) == 2


def test_fetch_with_retry_cooperative_cancellation_propagates_immediately() -> None:
    cancel_event = Event()

    class CancellingTransport:
        def fetch(self, _url: str) -> PageResponse:
            cancel_event.set()
            return PageResponse(status_code=429, headers={"Retry-After": "1"})

    with concurrent_cancellation(cancel_event):
        with pytest.raises(ConcurrentWorkCancelled, match="cancelled by coordinator"):
            fetch_with_retry(CancellingTransport(), "https://example.test", retries=2)
