"""Observed scalar rows are selected by envelope, not dictionary order.

Authored only. The fake source calls also compare complete telemetry records
with a metadata-free control, preserving header-driven accounting contracts.
"""

from copy import deepcopy
from datetime import date

import pytest

import linkscope.sources.ahrefs as ahrefs
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets

DAY = date(2026, 8, 17)
HOST = "client.example"


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


@pytest.mark.parametrize("cost_key,wrapper", [
    ("domain-rating", "domain_rating"), ("backlinks-stats", "metrics"),
    ("metrics", "metrics"), ("limits-and-usage", "limits_and_usage"),
])
@pytest.mark.parametrize("payload,expected", [({}, 0), ({"field": None}, 1), ({"field": 0}, 1)])
def test_scalar_metadata_order_does_not_change_observed_rows(cost_key, wrapper, payload, expected):
    for metadata in ({}, {"request": "known"}, None, "request-id"):
        first = {"metadata": metadata, wrapper: payload}
        last = {wrapper: payload, "metadata": metadata}
        assert ahrefs._returned_row_count(first, cost_key) == expected
        assert ahrefs._returned_row_count(last, cost_key) == expected


@pytest.mark.parametrize("body", [
    None, [], {}, {"error": "not a result"}, {"metadata": {"count": 9}},
    {"domain_rating": None}, {"domain_rating": []}, {"domain_rating": "wrong shape"},
])
def test_missing_or_malformed_known_scalar_wrapper_is_not_a_row(body):
    assert ahrefs._returned_row_count(body, "domain-rating") == 0


def test_list_observations_unknown_cost_fallback_and_runtime_override_are_preserved(monkeypatch):
    assert ahrefs._returned_row_count({"pages": []}, "top-pages") == 0
    assert ahrefs._returned_row_count({"pages": [None, {}]}, "top-pages") == 2
    assert ahrefs._returned_row_count({"first": {}, "later": {"value": 1}}, "custom") == 0
    assert ahrefs._returned_row_count({"first": {"value": 1}}, "custom") == 1
    monkeypatch.setitem(ahrefs._RETURN_LIST_FIELDS, "domain-rating", "injected_rows")
    assert ahrefs._returned_row_count(
        {"domain_rating": {}, "injected_rows": [{}, {}, {}]}, "domain-rating",
    ) == 3


class EnvelopeTransport:
    def __init__(self, body, headers):
        self.body = deepcopy(body)
        self.headers = dict(headers)
        self.calls = []

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        self.calls.append((method, path, dict(params or {})))
        return ahrefs.HttpResponse(
            status_code=200, headers=dict(self.headers), body=deepcopy(self.body),
        )


def _read(method_name, body, headers):
    transport = EnvelopeTransport(body, headers)
    source = ahrefs.AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, retries=0,
        clock=lambda: 0.0, sleep=lambda seconds: None, today=DAY,
    )
    result = getattr(source, method_name)(HOST)
    return result, source, transport


@pytest.mark.parametrize("method_name,wrapper,payload,requests", [
    ("domain_rating", "domain_rating", {"domain_rating": 42}, 1),
    ("organic_metrics", "metrics", {"org_traffic": 9, "org_keywords": 3}, 1),
    ("backlink_stats", "metrics", {"live": 20, "live_refdomains": 8}, 2),
])
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("headers,expected_units", [
    ({}, 50),
    ({"x-api-units-cost-total-actual": "7"}, 7),
    ({"x-api-cache": "hit"}, 0),
    ({"x-api-units-cost-total-actual": "0", "x-api-cache": "hit"}, 0),
    ({"x-api-units-cost-total-actual": "7", "x-api-cache": "hit"}, 7),
    ({"x-api-units-actual": "7"}, 50),  # Not allowlisted: do not treat it as evidence.
])
def test_real_source_records_and_accounting_match_metadata_free_control(
    method_name, wrapper, payload, requests, empty, headers, expected_units,
):
    payload = {} if empty else payload
    control, expected, expected_transport = _read(method_name, {wrapper: payload}, headers)
    # A nonempty metadata object is the adversary for an empty scalar, and an
    # empty object is the adversary for a populated scalar.
    metadata = {"request": "metadata is not a result"} if empty else {}
    actual, source, transport = _read(method_name, {"metadata": metadata, wrapper: payload}, headers)
    assert actual == control
    assert source.ledger == expected.ledger
    assert [row.returned_rows for row in source.ledger] == [0 if empty else 1] * requests
    assert [row.measured_units for row in source.ledger] == [expected_units] * requests
    assert [row.modeled_units for row in source.ledger] == [50] * requests
    assert source.measured_units == requests * expected_units
    assert source.paid_calls == expected.paid_calls == requests
    assert transport.calls == expected_transport.calls
