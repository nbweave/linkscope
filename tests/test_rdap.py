# -*- coding: utf-8 -*-
"""RDAP domain age through IANA fixtures only; sockets are always blocked."""

from __future__ import annotations

from datetime import date

import pytest

from linkscope.modules.rdap import (
    IANA_BOOTSTRAP_URL,
    FakeTransport,
    PageResponse,
    lookup_domain_age,
)
from tests.offline_ahrefs import block_sockets

HOST = "client.example"
REGISTRY = "https://rdap.registry.example/v1/"
RDAP_URL = f"{REGISTRY}domain/{HOST}"
TODAY = date(2026, 8, 17)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _bootstrap(*, urls: list[str] | None = None, tlds: list[str] | None = None) -> dict:
    return {
        "services": [
            [
                tlds or ["example"],
                urls or [REGISTRY],
            ]
        ]
    }


def _rdap(*events: dict, **extra: object) -> dict:
    payload: dict = {"events": list(events)}
    payload.update(extra)
    return payload


def _transport(domain_payload: object, *, bootstrap: object | None = None) -> FakeTransport:
    return FakeTransport(
        {
            IANA_BOOTSTRAP_URL: _bootstrap() if bootstrap is None else bootstrap,
            RDAP_URL: domain_payload,
        }
    )


def test_bootstrap_referral_selects_authoritative_registry_and_fills_age() -> None:
    transport = _transport(
        _rdap(
            {
                "eventAction": "registration",
                "eventDate": "2018-01-01T12:34:56Z",
            },
            {"eventAction": "last changed", "eventDate": "2024-01-01"},
        ),
        bootstrap=_bootstrap(urls=[REGISTRY, "https://unused.registry.example/"]),
    )

    result = lookup_domain_age(HOST, transport, today=TODAY)

    assert result is not None
    assert result["available"] is True
    assert result["registration_date"] == "2018-01-01"
    assert result["source"] == "rdap"
    assert result["age_years"] == pytest.approx((TODAY - date(2018, 1, 1)).days / 365.25)
    assert transport.calls == [IANA_BOOTSTRAP_URL, RDAP_URL]


def test_bootstrap_is_reused_for_multiple_domains_on_one_transport() -> None:
    other = "rival.example"
    other_url = f"{REGISTRY}domain/{other}"
    transport = FakeTransport(
        {
            IANA_BOOTSTRAP_URL: _bootstrap(),
            RDAP_URL: _rdap({"eventAction": "registration", "eventDate": "2018-01-01"}),
            other_url: _rdap({"eventAction": "registration", "eventDate": "2019-01-01"}),
        }
    )

    assert lookup_domain_age(HOST, transport, today=TODAY) is not None
    assert lookup_domain_age(other, transport, today=TODAY) is not None

    assert transport.calls == [IANA_BOOTSTRAP_URL, RDAP_URL, other_url]


def test_registered_and_create_events_are_accepted_and_earliest_wins() -> None:
    transport = _transport(
        _rdap(
            {"eventAction": "registration", "eventDate": "2019-01-01"},
            {"action": "registered", "eventDate": "2015-06-15"},
            {"eventAction": "create", "eventDate": "2012-12-31"},
        )
    )

    result = lookup_domain_age("https://www.client.example/path", transport, today=TODAY)

    assert result is not None
    assert result["registration_date"] == "2012-12-31"
    assert transport.calls == [IANA_BOOTSTRAP_URL, RDAP_URL]


def test_missing_tld_in_bootstrap_is_cleanly_unavailable() -> None:
    transport = _transport({}, bootstrap=_bootstrap(tlds=["other"]))

    assert lookup_domain_age(HOST, transport, today=TODAY) is None
    assert transport.calls == [IANA_BOOTSTRAP_URL]


def test_404_registry_response_is_none() -> None:
    transport = _transport(PageResponse(status_code=404, body=""))
    assert lookup_domain_age(HOST, transport, today=TODAY) is None


def test_junk_bootstrap_or_domain_json_is_none() -> None:
    assert lookup_domain_age(HOST, FakeTransport({IANA_BOOTSTRAP_URL: "not-json"}), today=TODAY) is None
    assert lookup_domain_age(HOST, _transport("not-json <html>"), today=TODAY) is None


def test_events_without_accepted_registration_is_none() -> None:
    transport = _transport(
        PageResponse(
            status_code=200,
            body={"events": [{"eventAction": "last changed", "eventDate": "2020-01-01"}]},
        )
    )
    assert lookup_domain_age(HOST, transport, today=TODAY) is None


def test_no_transport_or_non_domain_host_is_none() -> None:
    assert lookup_domain_age(HOST, None, today=TODAY) is None
    assert lookup_domain_age("localhost", FakeTransport(), today=TODAY) is None
