"""Independent evidence contracts through preserved helpers and collect()."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from linkscope.collect import engine, enrichment
from linkscope.collect.models import Scratch
from linkscope.modules.collect import collect
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 9, 12)
STAMP = "2026-09-12T10:00:00Z"
AGE_SOURCES = {"rdap", "wayback", "unknown"}
INDEX_SOURCES = {"google_cse", "serper", "unknown"}


@pytest.fixture(autouse=True)
def _no_network():
    with block_sockets():
        yield


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (True, None), (False, None), (-1, None),
     (float("nan"), None), (float("inf"), None), ([], None), ({}, None),
     (set(), None), ((), None), ("bad", None), ("2.5", 2.5), (0, 0.0), (2.5, 2.5)],
)
def test_numeric_age_parser_keeps_missing_distinct_from_zero(value, expected):
    assert enrichment.parse_numeric_age(value) == expected
    assert engine._parse_numeric_age(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ([], None), ({}, None), (set(), None), ((), None),
     (-1, None), (float("nan"), None), (float("inf"), None), ("bad", None),
     (0, 0), (1.9, 1), ("12", 12), ("1.9", None), ("", None)],
)
def test_count_parser_retains_legacy_numeric_coercion(value, expected):
    assert enrichment.parse_count_val(value) == expected
    assert engine._parse_count_val(value) == expected


@pytest.mark.parametrize(
    ("injected", "registration", "age", "source"),
    [(0, None, 0.0, "unknown"), (2.5, None, 2.5, "unknown"),
     ("2025-09-12T11:00:00Z", "2025-09-12", 365 / 365.25, "rdap"),
     ("2027-09-12", "2027-09-12", 0.0, "rdap"),
     ({"registration_date": "2025-09-12", "age_years": -1},
      "2025-09-12", 365 / 365.25, "rdap"),
     ({"registration_date": "2020-01-01", "age_years": 0, "source": "wayback"},
      "2020-01-01", 0.0, "wayback"),
     ({"age_years": "4.5", "source": "unrecognized"}, None, 4.5, "unknown")],
)
def test_age_dialects_keep_precedence_source_and_field_order(
    injected, registration, age, source,
):
    before = deepcopy(injected)
    result = enrichment.normalize_domain_age(injected, DAY, sources=lambda: AGE_SOURCES)
    assert result == {
        "available": True, "registration_date": registration, "age_years": age, "source": source,
    }
    assert list(result) == ["available", "registration_date", "age_years", "source"]
    assert injected == before


@pytest.mark.parametrize(
    "injected",
    [None, True, False, -1, "2.5", "bad-date", [], {},
     {"available": False, "age_years": 5}, {"registration_date": "bad", "age_years": -1}],
)
def test_unavailable_age_does_not_read_source_policy(injected):
    def forbidden():
        raise AssertionError("source policy read before usable evidence")

    assert enrichment.normalize_domain_age(injected, DAY, sources=forbidden) is None


@pytest.mark.parametrize(
    ("injected", "count", "source", "captured"),
    [(0, 0, "google_cse", STAMP), (1.9, 1, "google_cse", STAMP),
     ({"count": "0", "value": 90}, 0, "google_cse", STAMP),
     ({"value": "12", "source": "serper"}, 12, "serper", STAMP),
     ({"count": 5, "source": "unknown", "captured_at": " recorded "},
      5, "unknown", " recorded "),
     ({"count": 5, "source": "other", "captured_at": "   "}, 5, "google_cse", STAMP)],
)
def test_index_dialects_keep_count_presence_and_capture_precedence(
    injected, count, source, captured,
):
    before = deepcopy(injected)
    result = enrichment.normalize_indexed_pages(injected, STAMP, sources=lambda: INDEX_SOURCES)
    assert result == {
        "available": True, "count": count, "source": source, "captured_at": captured,
    }
    assert list(result) == ["available", "count", "source", "captured_at"]
    assert injected == before


@pytest.mark.parametrize(
    "injected",
    [None, True, False, -1, "12", [], {}, {"count": None, "value": 12},
     {"available": False, "count": 12}, {"count": "1.5"}],
)
def test_unavailable_index_does_not_read_source_policy(injected):
    def forbidden():
        raise AssertionError("source policy read before usable count")

    assert enrichment.normalize_indexed_pages(injected, STAMP, sources=forbidden) is None


def test_age_callback_replacement_is_visible_within_the_same_normalization(monkeypatch):
    events = []

    def numeric(value):
        events.append(("numeric", value))
        monkeypatch.setattr(enrichment, "years_between", lambda reg, today: 13.0)
        return None

    def parse_date(value):
        events.append(("date", value))
        monkeypatch.setattr(enrichment, "parse_numeric_age", numeric)
        return "2020-01-01"

    monkeypatch.setattr(enrichment, "parse_iso_date", parse_date)
    result = enrichment.normalize_domain_age(
        {"registration_date": "input", "age_years": "unavailable"}, DAY,
        sources=lambda: AGE_SOURCES,
    )
    assert result["age_years"] == 13.0
    assert events == [("date", "input"), ("numeric", "unavailable")]


def test_count_callback_is_loaded_before_mapping_arguments(monkeypatch):
    events = []

    def original(value):
        events.append(("original", value))
        return 4

    def replacement(value):
        events.append(("replacement", value))
        return 99

    class RebindingEvidence(dict):
        def get(self, key, default=None):
            if key == "value":
                monkeypatch.setattr(enrichment, "parse_count_val", replacement)
            return super().get(key, default)

    monkeypatch.setattr(enrichment, "parse_count_val", original)
    evidence = RebindingEvidence(count=4)
    result = enrichment.normalize_indexed_pages(evidence, STAMP, sources=lambda: INDEX_SOURCES)
    assert result["count"] == 4
    assert events == [("original", 4)]
    assert enrichment.parse_count_val is replacement


def test_source_enum_is_loaded_after_numeric_callback(monkeypatch):
    def parse(value):
        monkeypatch.setattr(engine, "INDEX_SOURCES", {"custom"})
        return 7

    monkeypatch.setattr(enrichment, "parse_count_val", parse)
    assert engine._normalize_indexed_pages({"count": 7, "source": "custom"}, STAMP) == {
        "available": True, "count": 7, "source": "custom", "captured_at": STAMP,
    }


def test_preserved_helper_and_auxiliary_type_identities():
    for name in ("years_between", "parse_numeric_age", "parse_iso_date", "parse_count_val"):
        assert getattr(enrichment, name).__module__ == "linkscope.collect.enrichment"
    assert engine._parse_count_val is enrichment.parse_count_val
    assert engine._parse_numeric_age is enrichment.parse_numeric_age
    assert engine._parse_iso_date is enrichment.parse_iso_date
    assert enrichment.AuxSession.__module__ == "linkscope.collect.enrichment"


def test_canonical_injected_entry_wins_even_when_unavailable():
    for value in (None, False, 0):
        store = {"client.example": value, "https://www.client.example/": 99}
        assert enrichment.lookup_injected(
            store, "client.example", "https://www.client.example/",
        ) is value


def test_joined_unavailable_results_do_not_trigger_synchronous_retries():
    events = []
    profiles = [{"domain": "client.example"}, {"domain": "rival.example"}]
    scratch = Scratch()

    def transports():
        events.append("transports")
        return object(), object()

    def results():
        events.append("join")
        return {"ages": {"client.example": None, "rival.example": 0}, "structure": None}

    def check(label):
        events.append(label)

    def forbidden(*args, **kwargs):
        raise AssertionError("joined unavailable result retried")

    enrichment.enrich_collection_profiles(
        profiles, on=DAY, produced_at=STAMP, ages_store=None, index_store=0,
        structure_in=None, aux_session=SimpleNamespace(results=results), scratch=scratch,
        transports=transports, lookup_age=forbidden, discover=forbidden,
        deadline=lambda: SimpleNamespace(check=check),
        apply_age=lambda p, value, day, log: enrichment.apply_domain_age(
            p, value, day, log, sources=lambda: AGE_SOURCES,
        ),
        apply_index=lambda p, value, stamp, log: enrichment.apply_indexed_pages(
            p, value, stamp, log, sources=lambda: INDEX_SOURCES,
        ),
        structure_sources=lambda: {"sitemap", "menu_crawl", "none"},
    )
    assert events == ["transports", "join", "collect-aux:after-join"]
    assert profiles[0]["domain_age"] == {
        "available": False, "registration_date": None, "age_years": None,
    }
    assert profiles[1]["domain_age"]["age_years"] == 0
    assert all(p["indexed_pages"]["count"] == 0 for p in profiles)
    assert "site_structure" not in profiles[0]
    assert scratch.diagnostics == [{"code": "MISSING_DOMAIN_AGE", "subjects": ["client.example"]}]


@pytest.mark.parametrize("value", [0, None, {"count": "12", "source": "serper"}])
def test_evidence_normalization_through_complete_fixture_collection(value):
    settings = {
        "geography": {"country_code": "US", "price_geo": "tier1"},
        "currency": "USD", "vertical": "standard", "horizon_months": 12,
        "monotonicity": True,
    }
    hosts = ["client.example", "a.example", "b.example", "c.example"]
    result = collect(
        hosts[0], hosts[1:], settings,
        source=FixtureSource(today=DAY), ahrefs_date=DAY, run_id="evidence-contract",
        now=datetime(2026, 9, 12, 10, tzinfo=timezone.utc),
        domain_ages=0, indexed_pages={host: deepcopy(value) for host in hosts},
    )
    assert result.ok and result.document is not None
    assert result.document["produced_at"] == STAMP
    for profile in [result.document["client"], *result.document["competitors"]]:
        assert profile["domain_age"] == {
            "available": True, "registration_date": None, "age_years": 0.0, "source": "unknown",
        }
        assert profile["indexed_pages"]["available"] is (value is not None)
        assert profile["indexed_pages"]["count"] == (
            None if value is None else 12 if isinstance(value, dict) else 0
        )
    # The source-call sequence is not affected by optional evidence availability.
    assert [entry["call"] for entry in result.call_log[:4]] == [
        "preflight", "domain_rating", "backlink_stats", "organic_metrics",
    ]
