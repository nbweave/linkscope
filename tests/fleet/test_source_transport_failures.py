"""Offline failure-path checks for the injected Ahrefs transport."""

from __future__ import annotations

import pytest

from linkscope.sources.ahrefs import AhrefsSource, HttpResponse
from linkscope.sources.base import SourceHttpError, SourceTimeout
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, block_sockets


def test_ahrefs_timeout_retries_once_then_raises_source_timeout() -> None:
    transport = FakeTransport().set_default(timeout=True)
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=1,
        retry_pauses=(0.0,),
        sleep=lambda _seconds: None,
    )

    with block_sockets(), pytest.raises(SourceTimeout):
        source.domain_rating("client.example")

    assert len(transport.calls) == 2


def test_ahrefs_malformed_http_error_preserves_status_and_raw_text() -> None:
    raw_text = "upstream returned malformed json"
    transport = FakeTransport().set_default(status_code=500, body=raw_text)
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
    )

    with block_sockets(), pytest.raises(SourceHttpError) as caught:
        source.domain_rating("client.example")

    assert caught.value.status_code == 500
    assert raw_text in str(caught.value)


def test_http_response_retry_after_missing_invalid_and_numeric() -> None:
    assert HttpResponse(status_code=200).retry_after is None
    assert HttpResponse(status_code=429, headers={"Retry-After": "abc"}).retry_after is None
    assert HttpResponse(status_code=429, headers={"retry-after": "1.5"}).retry_after == 1.5


def test_ahrefs_source_rejects_invalid_field_cost_mode() -> None:
    with block_sockets(), pytest.raises(ValueError, match="field_cost_mode"):
        AhrefsSource(
            transport=FakeTransport(),
            api_key=DUMMY_API_KEY,
            field_cost_mode="guess",
        )
