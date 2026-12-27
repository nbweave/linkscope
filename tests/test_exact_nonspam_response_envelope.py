"""Exact-G must distinguish a valid empty page from unavailable source data."""

from __future__ import annotations

import copy
import json
import socket
from collections import deque
from datetime import date
from typing import Any, Mapping

import pytest

from linkscope.sources.ahrefs import (
    PATHS,
    AhrefsSource,
    HttpResponse,
    _parse_exact_refdomain_page,
)
from linkscope.sources.base import ExactNonSpamRefdomains, inner_list

CLIENT = "client.example"
DAY = date(2026, 2, 1)

MALFORMED_RESPONSES = [
    pytest.param(None, id="null-payload"),
    pytest.param([], id="array-payload"),
    pytest.param("not-json", id="string-payload"),
    pytest.param(42, id="number-payload"),
    pytest.param(False, id="boolean-payload"),
    pytest.param({}, id="missing-refdomains"),
    pytest.param({"error": "synthetic failure"}, id="error-string"),
    pytest.param({"error": {"message": "synthetic failure"}}, id="error-object"),
    pytest.param({"error": {}, "refdomains": []}, id="error-with-empty-page"),
    pytest.param(
        {
            "error": {"message": "synthetic failure"},
            "refdomains": [{"domain": "z-spam.example"}],
        },
        id="error-with-nonempty-page",
    ),
    pytest.param({"error": None, "refdomains": []}, id="null-error-field"),
    pytest.param({"refdomains": None}, id="null-refdomains"),
    pytest.param({"refdomains": {}}, id="object-refdomains"),
    pytest.param({"refdomains": ""}, id="string-refdomains"),
    pytest.param({"refdomains": 0}, id="number-refdomains"),
    pytest.param({"refdomains": False}, id="boolean-refdomains"),
    pytest.param({"refdomains": ()}, id="tuple-is-not-json-array"),
]


@pytest.fixture(autouse=True)
def _offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("this regression must not construct a live transport or socket")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr("linkscope.sources.ahrefs.HttpxTransport", forbidden)


class ScriptedTransport:
    """HTTP-shaped, synthetic responses; never default to an empty page."""

    def __init__(self, pages: list[Any], total: int) -> None:
        self.pages = deque(copy.deepcopy(pages))
        self.total = total
        self.exact_requests: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        del headers, timeout
        assert method == "GET"
        request = dict(params or {})
        assert request["target"] == CLIENT
        if path == PATHS["backlinks-stats"]:
            body = {"metrics": {"live": self.total, "live_refdomains": self.total}}
        else:
            assert path == PATHS["refdomains"]
            assert request["history"] == "live"
            assert "where" in request
            self.exact_requests.append(request)
            assert self.pages, "unexpected extra exact-G request"
            body = self.pages.popleft()
        return HttpResponse(status_code=200, body=body)


def _source(pages: list[Any], total: int = 42) -> tuple[AhrefsSource, ScriptedTransport]:
    transport = ScriptedTransport(pages, total)
    source = AhrefsSource(
        transport=transport,
        api_key="offline-only-not-a-key",
        today=DAY,
        retries=0,
        clock=lambda: 0.0,
        exact_nonspam_row_budget=total,
    )
    # Populate the same-run aggregate through the real adapter, not private state.
    assert source.backlink_stats(CLIENT).today.live_refdomains == total
    assert source.admit_exact_nonspam_cohort([CLIENT])
    return source, transport


@pytest.mark.parametrize("body", MALFORMED_RESPONSES)
def test_exact_page_parser_rejects_invalid_envelope(body: Any) -> None:
    assert _parse_exact_refdomain_page(body) is None


@pytest.mark.parametrize("body", MALFORMED_RESPONSES)
@pytest.mark.parametrize("after_rows", [False, True], ids=["first-page", "terminal-page"])
def test_invalid_envelope_never_becomes_exact_population(body: Any, after_rows: bool) -> None:
    prefix = [{"refdomains": [{"domain": "a-spam.example"}]}] if after_rows else []
    source, transport = _source([*prefix, body])

    assert source.exact_non_spam_refdomains(CLIENT) is None
    assert len(transport.exact_requests) == len(prefix) + 1
    assert not transport.pages


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param({"refdomains": []}, [], id="explicit-empty-array"),
        pytest.param({"refdomains": [], "metadata": {}}, [], id="extra-metadata"),
        pytest.param(
            {"refdomains": [{"domain": "WWW.Spam.example"}]},
            ["WWW.Spam.example"],
            id="preserve-raw-vendor-domain",
        ),
    ],
)
def test_exact_page_parser_preserves_valid_pages(body: Any, expected: list[str]) -> None:
    assert _parse_exact_refdomain_page(body) == expected


@pytest.mark.parametrize(
    ("pages", "total", "expected"),
    [
        pytest.param([[]], 42, 42, id="zero-spam"),
        pytest.param([["A-spam.example", "WWW.Spam.example"], []], 42, 40, id="short-page"),
        pytest.param(
            [[f"spam-{i:03d}.example" for i in range(42)], []],
            42, 0, id="all-spam-terminal-probe",
        ),
        pytest.param(
            [[f"spam-{i:03d}.example" for i in range(250)], ["spam-250.example"], []],
            300, 49, id="full-short-empty-pagination",
        ),
    ],
)
def test_valid_exhaustion_preserves_exact_complement(
    pages: list[list[str]], total: int, expected: int,
) -> None:
    payloads = [{"refdomains": [{"domain": name} for name in page]} for page in pages]
    source, transport = _source(payloads, total)

    assert source.exact_non_spam_refdomains(CLIENT) == ExactNonSpamRefdomains(
        target=CLIENT, current=expected, year_ago=None, source="ahrefs",
    )
    assert len(transport.exact_requests) == len(pages)
    assert not transport.pages
    for index, request in enumerate(transport.exact_requests[1:], start=1):
        cursor = json.loads(request["where"])["and"][1]
        assert cursor == {"field": "domain", "is": ["gt", pages[index - 1][-1]]}


@pytest.mark.parametrize("row", [None, {}, {"domain": None}, {"domain": ""}, {"domain": 7}])
def test_invalid_row_does_not_become_an_empty_page(row: Any) -> None:
    assert _parse_exact_refdomain_page({"refdomains": [row]}) is None


@pytest.mark.parametrize("body", [None, {}, {"refdomains": None}, {"refdomains": {}}])
def test_shared_list_helper_keeps_permissive_behavior(body: Any) -> None:
    assert inner_list(body, "refdomains") == []
