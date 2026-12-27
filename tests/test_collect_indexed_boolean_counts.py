"""Regressions: Boolean flags must not become indexed-page measurements."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date, datetime, timezone
from functools import partial

import pytest

from linkscope.analysis.forecast_inputs import _forecast_pages_block
from linkscope.analysis.subjects import _extract_subjects
from linkscope.collect import engine, enrichment
from linkscope.collect.models import Scratch
from linkscope.modules.collect import collect
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 9, 12)
STAMP = "2026-09-12T10:00:00Z"
SOURCES = {"google_cse", "serper", "unknown"}


@pytest.mark.parametrize("flag", [True, False])
def test_boolean_count_rejected_through_preserved_parser_aliases(flag):
    assert enrichment.parse_count_val(flag) is None
    assert engine._parse_count_val(flag) is None


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("field", ["count", "value"])
def test_boolean_envelopes_are_unavailable_without_reading_source_policy(flag, field):
    def forbidden():
        raise AssertionError("invalid count reached source attribution")

    evidence = {field: flag, "source": "serper", "captured_at": STAMP}
    before = deepcopy(evidence)
    assert enrichment.normalize_indexed_pages(evidence, STAMP, sources=forbidden) is None
    assert evidence == before
    assert enrichment.normalize_indexed_pages(flag, STAMP, sources=forbidden) is None


@pytest.mark.parametrize("flag", [True, False])
def test_present_boolean_count_does_not_fall_through_to_value_alias(flag):
    assert enrichment.normalize_indexed_pages(
        {"count": flag, "value": 42}, STAMP, sources=lambda: SOURCES,
    ) is None


@pytest.mark.parametrize("zero", [0, 0.0, "0"])
def test_numeric_zero_remains_available_after_boolean_rejection(zero):
    assert enrichment.normalize_indexed_pages(
        {"count": zero}, STAMP, sources=lambda: SOURCES,
    ) == {"available": True, "count": 0, "source": "google_cse", "captured_at": STAMP}


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("field", ["count", "value"])
def test_boolean_count_matches_missing_evidence_through_collection_and_consumers(
    tmp_path, flag, field,
):
    hosts = ["client.example", "a.example", "b.example", "c.example"]
    settings = {
        "geography": {"country_code": "US", "price_geo": "tier1"},
        "currency": "USD", "vertical": "standard", "horizon_months": 12,
        "monotonicity": True,
    }

    def run(value, path):
        pages = {hosts[0]: {field: value}, hosts[1]: 0, hosts[2]: 10, hosts[3]: 20}
        # The normalized host entry, even when unavailable, outranks this alias.
        pages["https://www.client.example/"] = 99
        return collect(
            "https://www.client.example/", hosts[1:], settings,
            source=FixtureSource(today=DAY), ahrefs_date=DAY, run_id="boolean-count",
            now=datetime(2026, 9, 12, 10, tzinfo=timezone.utc),
            domain_ages=0, indexed_pages=pages, out_path=path,
        )

    actual_path, missing_path = tmp_path / "boolean.json", tmp_path / "missing.json"
    with block_sockets():
        actual = run(flag, actual_path)
        missing = run(None, missing_path)
    assert actual.ok and missing.ok
    assert actual.document == missing.document
    assert actual.call_log == missing.call_log
    assert actual.diagnostics == missing.diagnostics
    assert actual_path.read_bytes() == missing_path.read_bytes()
    raw = json.loads(actual_path.read_text(encoding="utf-8"))
    assert raw["client"]["indexed_pages"] == {"available": False, "count": None}
    assert [p["indexed_pages"]["count"] for p in raw["competitors"]] == [0, 10, 20]
    index_diagnostics = [d for d in actual.diagnostics if d["code"] == "MISSING_INDEXED_PAGES"]
    assert index_diagnostics == [{"code": "MISSING_INDEXED_PAGES", "subjects": [hosts[0]]}]

    # Follow real read-only consumers: no forged 0/1 measurement reaches ratios.
    client, competitors = _extract_subjects(raw)
    assert client.indexed_pages is None
    assert [p.indexed_pages for p in competitors] == [0.0, 10.0, 20.0]
    assortment, average, client_pages, diagnostics = _forecast_pages_block(client, competitors)
    assert assortment["available"] is False
    assert client_pages["available"] is False
    assert average["available"] is True and average["value"] == 10.0
    assert diagnostics[0]["code"] == "MISSING_INDEXED_PAGES"


def test_invalid_count_is_not_replaced_by_a_valid_sibling_value():
    """A present-but-invalid ``count`` is the answer; ``value`` is not a retry."""
    assert enrichment.normalize_indexed_pages(
        {"count": False, "value": 300}, STAMP, sources=lambda: SOURCES,
    ) is None
    assert enrichment.normalize_indexed_pages(
        {"count": True, "value": 300}, STAMP, sources=lambda: SOURCES,
    ) is None
    # The fallback applies only when the key itself is absent.
    assert enrichment.normalize_indexed_pages(
        {"value": 300}, STAMP, sources=lambda: SOURCES,
    ) == {
        "available": True, "count": 300,
        "source": "google_cse", "captured_at": STAMP,
    }


def test_rejected_boolean_evidence_does_not_activate_a_provider():
    """Rejecting malformed evidence records an absence, it does not go fetch."""
    profiles = [{"domain": "client.example"}, {"domain": "rival.example"}]
    scratch = Scratch()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("malformed injected evidence must not activate a provider")

    enrichment.enrich_collection_profiles(
        profiles,
        on=DAY,
        produced_at=STAMP,
        ages_store={"client.example": 0, "rival.example": 1},
        index_store={"client.example": {"count": True}, "rival.example": 0},
        structure_in=[],
        aux_session=None,
        scratch=scratch,
        transports=lambda: (None, None),
        lookup_age=forbidden,
        discover=forbidden,
        deadline=lambda: None,
        apply_age=partial(enrichment.apply_domain_age, sources=lambda: {"rdap", "unknown"}),
        apply_index=partial(enrichment.apply_indexed_pages, sources=lambda: SOURCES),
        structure_sources=lambda: {"sitemap"},
    )
    assert profiles[0]["indexed_pages"] == {"available": False, "count": None}
    assert profiles[1]["indexed_pages"]["count"] == 0
    assert scratch.diagnostics == [
        {"code": "MISSING_INDEXED_PAGES", "subjects": ["client.example"]}
    ]
    assert scratch.call_log == []
