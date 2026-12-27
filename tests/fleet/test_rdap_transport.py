"""Adversarial RDAP transport parsing tests; all requests stay offline."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from linkscope.modules.rdap import IANA_BOOTSTRAP_URL, lookup_domain_age
from tests.offline_ahrefs import block_sockets

REGISTRY = "https://rdap.registry.example/v1/"
DOMAIN_URL = f"{REGISTRY}domain/client.example"
TODAY = date(2026, 8, 21)


class InjectedTransport:
    """A deterministic transport that records every attempted request."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    def fetch(self, url: str) -> Any:
        self.calls.append(url)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


@pytest.fixture(autouse=True)
def _offline() -> Any:
    with block_sockets():
        yield


def _bootstrap() -> dict[str, Any]:
    return {"services": [[["example"], [REGISTRY]]]}


def _response(body: Any, status_code: int = 200) -> dict[str, Any]:
    return {"status_code": status_code, "body": body}


@pytest.mark.parametrize(
    "bootstrap",
    [
        None,
        [],
        {"services": None},
        {"services": {}},
        {"services": [[]]},
        {"services": [["example", [REGISTRY]]]},
        {"services": [[["example"], "not-a-list"]]},
        {"services": [[["example"], ["mailto:registry@example.invalid"]]]},
    ],
    ids=[
        "null",
        "list",
        "missing-services-value",
        "mapping-services",
        "short-service",
        "scalar-tlds",
        "scalar-urls",
        "no-http-url",
    ],
)
def test_malformed_iana_bootstrap_is_unavailable(
    bootstrap: Any,
) -> None:
    transport = InjectedTransport([_response(bootstrap)])

    assert lookup_domain_age("client.example", transport, today=TODAY) is None
    assert transport.calls == [IANA_BOOTSTRAP_URL]


@pytest.mark.parametrize(
    "events",
    [
        None,
        {},
        "not-an-event-list",
        [None],
        ["not-a-mapping"],
        [{}],
        [{"eventAction": "registration"}],
        [{"eventAction": "registration", "eventDate": None}],
        [{"eventAction": "registration", "eventDate": "not-a-date"}],
        [{"eventAction": "registration", "eventDate": "2026-02-30"}],
    ],
)
def test_malformed_domain_events_or_dates_fail_closed(events: Any) -> None:
    transport = InjectedTransport(
        [_response(_bootstrap()), _response({"events": events})]
    )

    assert lookup_domain_age("client.example", transport, today=TODAY) is None
    assert transport.calls == [IANA_BOOTSTRAP_URL, DOMAIN_URL]


def test_bootstrap_timeout_retry_exhaustion_returns_none_with_two_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("linkscope.fetch.time.sleep", pauses.append)
    transport = InjectedTransport([TimeoutError("first"), TimeoutError("second")])

    assert lookup_domain_age("client.example", transport, today=TODAY) is None
    assert transport.calls == [IANA_BOOTSTRAP_URL, IANA_BOOTSTRAP_URL]
    assert len(transport.calls) == 2
    assert pauses == [3.0]


def test_empty_bytes_bootstrap_body_is_unavailable() -> None:
    transport = InjectedTransport([_response(b"")])

    assert lookup_domain_age("client.example", transport, today=TODAY) is None
    assert transport.calls == [IANA_BOOTSTRAP_URL]
