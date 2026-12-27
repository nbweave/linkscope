# -*- coding: utf-8 -*-
"""Auxiliary HTTP timeout and retry contracts, entirely offline."""

from __future__ import annotations

import inspect
from datetime import date
from typing import Any

import pytest

from linkscope.fetch import PageResponse, fetch_with_retry
from linkscope.modules.pagecheck import HttpxPageTransport, check_pages
from linkscope.modules.rdap import (
    HttpxRdapTransport,
    IANA_BOOTSTRAP_URL,
    lookup_domain_age,
)
from linkscope.modules.structure import HttpxStructureTransport, discover_structure
from tests.offline_ahrefs import block_sockets


class _SequenceTransport:
    """Return or raise scripted values while recording requested URLs."""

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


def test_fetch_with_retry_retries_only_transient_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("linkscope.fetch.time.sleep", pauses.append)
    transient = _SequenceTransport(
        PageResponse(status_code=503),
        PageResponse(status_code=200, body="ok"),
    )

    response = fetch_with_retry(
        transient,
        "https://client.example/",
        retries=1,
        pause_seconds=2.0,
    )

    assert response is not None and response.status_code == 200
    assert len(transient.calls) == 2
    assert pauses == [2.0]

    permanent = _SequenceTransport(PageResponse(status_code=404))
    assert fetch_with_retry(permanent, "https://client.example/", retries=1) is not None
    assert len(permanent.calls) == 1


def test_auxiliary_live_transport_defaults_match_tz_12_2() -> None:
    def timeout_default(cls: type) -> float:
        return inspect.signature(cls.__init__).parameters["timeout"].default

    assert timeout_default(HttpxRdapTransport) == 8.0
    assert timeout_default(HttpxPageTransport) == 5.0
    assert timeout_default(HttpxStructureTransport) == 5.0
    assert tuple(inspect.signature(HttpxStructureTransport.__init__).parameters) == (
        "self",
        "timeout",
        "follow_redirects",
        "json_body",
        "client",
    )


def test_aux_transports_keep_caller_owned_legacy_clients_serial() -> None:
    class LegacyClient:
        def get(self, _url: str) -> None:
            return None

    class ConcurrentClient(LegacyClient):
        supports_concurrent_fetches = True

    for transport_type in (
        HttpxPageTransport,
        HttpxRdapTransport,
        HttpxStructureTransport,
    ):
        assert not transport_type(client=LegacyClient()).supports_concurrent_fetches
        assert transport_type(client=ConcurrentClient()).supports_concurrent_fetches


def test_rdap_retries_bootstrap_and_registry_with_three_second_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("linkscope.fetch.time.sleep", pauses.append)
    registry = "https://rdap.registry.example/v1/"
    transport = _SequenceTransport(
        PageResponse(status_code=503),
        PageResponse(
            status_code=200,
            body={"services": [[["example"], [registry]]]},
        ),
        TimeoutError("transient registry timeout"),
        PageResponse(
            status_code=200,
            body={
                "events": [
                    {
                        "eventAction": "registration",
                        "eventDate": "2018-01-01",
                    }
                ]
            },
        ),
    )

    result = lookup_domain_age(
        "client.example",
        transport,
        today=date(2026, 8, 20),
    )

    assert result is not None and result["registration_date"] == "2018-01-01"
    assert transport.calls[0:2] == [IANA_BOOTSTRAP_URL, IANA_BOOTSTRAP_URL]
    assert transport.calls[2:] == [
        f"{registry}domain/client.example",
        f"{registry}domain/client.example",
    ]
    assert pauses == [3.0, 3.0]


def test_structure_and_pagecheck_use_two_second_retry_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr("linkscope.fetch.time.sleep", pauses.append)
    sitemap = _SequenceTransport(
        PageResponse(status_code=503),
        PageResponse(
            status_code=200,
            body=(
                "<urlset><url><loc>https://client.example/a</loc></url></urlset>"
            ),
        ),
    )
    structure = discover_structure("client.example", sitemap)
    assert structure["source"] == "sitemap"
    assert pauses == [2.0]

    pauses.clear()
    pages = _SequenceTransport(
        TimeoutError("transient page timeout"),
        PageResponse(status_code=200, body="<html></html>"),
    )
    rows = check_pages(["https://client.example/"], pages)
    assert rows[0]["response_code"] == 200
    assert pauses == [2.0]
