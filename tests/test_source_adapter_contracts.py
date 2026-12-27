"""Offline differential and safety contracts at real source entrypoints."""

from __future__ import annotations

from datetime import date
from threading import Event

import pytest

from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.sources import ahrefs
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import DUMMY_API_KEY, ENDPOINTS, FakeTransport, block_sockets

DAY = date(2026, 9, 12)
PAST = date(2025, 9, 12)
HOST = "client.example"


@pytest.fixture(autouse=True)
def _no_network():
    with block_sockets():
        yield


def _source(transport):
    return AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, today=DAY,
        retries=0, clock=lambda: 0.0, sleep=lambda seconds: None,
    )


def _top_transport(*, headers=None, body=None):
    return FakeTransport().register(
        "GET", ENDPOINTS["top-pages"].path,
        body={"pages": [{"url": f"https://{HOST}/", "ur": 12.0}]} if body is None else body,
        headers=headers,
    )


@pytest.mark.parametrize("case", ["healthy", "empty", "partial"])
def test_shared_metric_records_agree_between_fixture_and_injected_adapter(case):
    transport = FakeTransport.for_case(case)
    # The rig's historical default depends on wall time. Explicit routes make
    # this comparison reproducible without changing the read-only test rig.
    for day, name in (
        (DAY, "backlinks-stats"),
        (PAST, "backlinks-stats-year-ago" if case == "healthy" else "backlinks-stats"),
    ):
        transport.register(
            "GET", ENDPOINTS["backlinks-stats"].path,
            fixture_case=case, fixture_name=name,
            params_contains={"date": day.isoformat()},
        )
    adapter, fixture = _source(transport), FixtureSource(case, today=DAY)
    target = "https://www.client.example/path"
    for method in ("domain_rating", "organic_metrics", "homepage_url_rating"):
        actual = getattr(adapter, method)(target)
        expected = getattr(fixture, method)(target)
        assert actual == expected
        assert type(actual) is type(expected)
        assert type(actual).__module__ == "linkscope.sources.base"
    assert adapter.backlink_stats(target) == fixture.backlink_stats(target)
    for limit in (0, 1, 3, None):
        assert adapter.dofollow_sample(target, limit=limit) == fixture.dofollow_sample(
            target, limit=limit,
        )
    assert adapter.organic_keywords(target, country="us", limit=3) == fixture.organic_keywords(
        target, country="us", limit=3,
    )
    # The live top-pages select intentionally omits traffic/keyword fields.
    # Compare only the shared selected projection, not richer fixture records.
    assert [(r.url, r.ur) for r in adapter.top_pages(target, limit=3)] == [
        (r.url, r.ur) for r in fixture.top_pages(target, limit=3)
    ]
    assert all(call["method"] == "GET" for call in transport.calls)


def test_top_page_replay_uses_a_snapshot_not_the_parser_mutated_body(monkeypatch):
    transport = _top_transport()
    source = _source(transport)
    original = ahrefs.parse_top_page

    def mutate_after_parsing(row):
        parsed = original(row)
        row["ur"] = 99.0
        return parsed

    monkeypatch.setattr(ahrefs, "parse_top_page", mutate_after_parsing)
    with source._capture_collection_telemetry() as journal:
        pages = source.top_pages(HOST)
        homepage = source.homepage_url_rating(HOST)
        assert source.ledger == []
        assert source.paid_calls == source.measured_units == 0
    assert pages[0].ur == homepage.url_rating == 12.0
    assert len(transport.calls) == len(journal) == 1
    source._commit_collection_telemetry(journal)
    assert source.ledger == journal
    assert source.paid_calls == 1


def test_cache_scope_is_source_identity_not_shared_transport_identity():
    transport = _top_transport()
    first, second = _source(transport), _source(transport)
    with first._capture_collection_telemetry() as journal:
        first.top_pages(HOST)
        second.top_pages(HOST)
        second.top_pages(HOST)
        first.homepage_url_rating(HOST)
    assert len(transport.calls) == 3
    assert len(journal) == 1 and first.ledger == []
    assert len(second.ledger) == second.paid_calls == 2
    # Ending a worker scope must not retain reuse for a later invocation.
    with first._capture_collection_telemetry() as next_journal:
        first.top_pages(HOST)
    assert len(transport.calls) == 4 and len(next_journal) == 1


def test_reuse_key_keeps_date_target_and_requested_rows_distinct():
    transport = _top_transport()
    source = _source(transport)
    with source._capture_collection_telemetry() as journal:
        source.top_pages(HOST, on=DAY, limit=25)
        source.top_pages("https://www.client.example/path", on=DAY, limit=25)
        source.top_pages(HOST, on=DAY, limit=24)
        source.top_pages(HOST, on=date(2026, 9, 13), limit=25)
        source.top_pages("other.example", on=DAY, limit=25)
    assert len(transport.calls) == len(journal) == 4
    assert [entry.requested_rows for entry in journal] == [25, 24, 25, 25]


def test_malformed_top_page_envelope_cannot_become_a_reusable_empty_page():
    transport = _top_transport(body={"pages": None})
    source = _source(transport)
    with source._capture_collection_telemetry() as journal:
        assert source.top_pages(HOST) == ()
        assert source.top_pages(HOST) == ()
    assert len(transport.calls) == len(journal) == 2


def test_cancellation_precedes_a_valid_cache_hit_and_scope_resets_after_error():
    transport = _top_transport()
    source = _source(transport)
    event = Event()
    with source._capture_collection_telemetry() as journal:
        with source._collection_abort_scope(event):
            source.top_pages(HOST)
            event.set()
            with pytest.raises(ConcurrentWorkCancelled):
                source.top_pages(HOST)
    assert len(transport.calls) == len(journal) == 1
    assert source.ledger == []
    source.top_pages(HOST)
    assert len(transport.calls) == 2 and source.paid_calls == 1


@pytest.mark.parametrize(
    ("headers", "measured"),
    [({"X-API-Units-Cost-Total-Actual": "0"}, 0),
     ({"x-api-cache": "HIT"}, 0),
     ({"x-api-cache": "hit", "x-api-units-cost-total-actual": "7"}, 7),
     ({"x-api-cache": "hit", "x-api-units-cost-total": "99"}, 0),
     ({"x-api-cache": "miss", "x-api-units-cost-total-actual": True}, 50),
     ({"x-api-units-cost-total-actual": "nan"}, 50)],
)
def test_actual_units_and_cache_header_precedence_remain_unchanged(headers, measured):
    source = _source(_top_transport(headers=headers))
    source.top_pages(HOST)
    entry = source.ledger[0]
    assert entry.modeled_units == 50
    assert entry.measured_units == entry.to_dict()["units"] == measured
    assert source.measured_units == source.units_consumed == measured
    assert source.paid_calls == 1
    assert list(entry.to_dict())[:8] == [
        "endpoint", "requested_rows", "returned_rows", "per_row_units",
        "planned_upper_units", "measured_units", "units", "modeled_units",
    ]


def test_explicit_journal_acceptance_preserves_caller_order():
    source = _source(FakeTransport.for_case("healthy"))
    with source._capture_collection_telemetry() as first:
        source.domain_rating(HOST)
        source.organic_metrics(HOST)
    with source._capture_collection_telemetry() as second:
        source.top_pages(HOST)
    assert source.ledger == []
    source._commit_collection_telemetry(second)
    source._commit_collection_telemetry(first)
    assert source.ledger == [*second, *first]
    assert source.paid_calls == 3


@pytest.mark.parametrize(
    "body",
    [{}, {"refdomains": None}, {"refdomains": {}},
     {"refdomains": [], "error": None}, {"refdomains": [None]},
     {"refdomains": [{"domain": ""}]}, {"refdomains": [{"domain": True}]}],
)
def test_exact_page_facade_does_not_treat_malformed_data_as_exhaustion(body):
    assert ahrefs._parse_exact_refdomain_page(body) is None


def test_exact_page_facade_distinguishes_terminal_empty_from_valid_rows():
    assert ahrefs._parse_exact_refdomain_page({"refdomains": []}) == []
    assert ahrefs._parse_exact_refdomain_page(
        {"refdomains": [{"domain": "www.donor.example"}]},
    ) == ["www.donor.example"]
