"""Offline failure-path tests for the shared auxiliary HTTP fetch transport."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from linkscope.fetch import HttpxTransport, PageResponse, fetch_with_retry
from tests.offline_ahrefs import block_sockets


class _SequenceTransport:
    """Return or raise scripted values while recording fetch attempts."""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.calls: list[str] = []

    def fetch(self, url: str) -> Any:
        self.calls.append(url)
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture(autouse=True)
def _offline() -> None:
    with block_sockets():
        yield


def test_fetch_with_retry_exhausts_timeout_retries_with_one_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("linkscope.fetch.time.sleep", pauses.append)
    transport = _SequenceTransport(TimeoutError("first"), TimeoutError("second"))

    response = fetch_with_retry(
        transport,
        "https://offline.example/",
        retries=1,
        pause_seconds=0.25,
    )

    assert response is None
    assert transport.calls == ["https://offline.example/"] * 2
    assert pauses == [0.25]


def test_httpx_transport_normalizes_injected_read_timeout() -> None:
    class TimeoutClient:
        def get(self, _url: str) -> Any:
            raise httpx.ReadTimeout("offline timeout")

    transport = HttpxTransport(client=TimeoutClient())

    with pytest.raises(TimeoutError) as caught:
        transport.fetch("https://offline.example/")

    assert type(caught.value) is TimeoutError


def test_httpx_transport_json_fallback_and_caller_owned_close() -> None:
    class Response:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = "not-json"
        url = "https://offline.example/final"

        def json(self) -> Any:
            raise ValueError("malformed JSON")

    class CallerOwnedClient:
        def __init__(self) -> None:
            self.closed = False

        def get(self, _url: str) -> Response:
            return Response()

        def close(self) -> None:
            self.closed = True

    client = CallerOwnedClient()
    transport = HttpxTransport(client=client, json_body=True)

    response = transport.fetch("https://offline.example/")
    transport.close()

    assert response.body == "not-json"
    assert response.url == "https://offline.example/final"
    assert client.closed is False


def test_fetch_with_retry_invalid_retry_after_falls_back_to_default_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("linkscope.fetch.time.sleep", pauses.append)
    transport = _SequenceTransport(
        PageResponse(
            status_code=429,
            headers={"Retry-After": "not-a-number"},
        ),
        PageResponse(status_code=200),
    )

    response = fetch_with_retry(
        transport,
        "https://offline.example/",
        retries=1,
        pause_seconds=0.25,
    )

    assert response is not None
    assert response.status_code == 200
    assert pauses == [0.25]


def test_httpx_transport_normalizes_injected_connect_error() -> None:
    class OfflineClient:
        def get(self, _url: str) -> Any:
            raise httpx.ConnectError("offline connect")

    transport = HttpxTransport(client=OfflineClient())

    with pytest.raises(ConnectionError) as caught:
        transport.fetch("https://offline.example/")

    assert type(caught.value) is ConnectionError
