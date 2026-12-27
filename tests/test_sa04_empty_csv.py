"""Regression for explicit empty CSV bypassing auto-competitor admission."""

from __future__ import annotations

import json
import socket
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from linkscope.collect import approval
from linkscope.collect.models import CollectIncompleteError
from linkscope.modules.collect import collect
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    SocketBlockedError,
    block_sockets,
)

# Every CSV form that normalizes to zero competitor entries. A blank CSV means
# "no explicit competitor list" for every source, exactly like the pipeline CLI
# normalization in linkscope/pipeline/__main__.py.
BLANK_CSV_FORMS = ["", " ", ",", ",,,", " , \t,\n"]


@pytest.mark.parametrize("value", ["", " ", ",", " , \t,\n"])
@pytest.mark.parametrize("from_settings", [False, True])
def test_empty_csv_discovers_candidates_but_never_admits_subject_metrics(
    tmp_path: Path, value: str, from_settings: bool,
) -> None:
    with block_sockets():
        source = AhrefsSource(
            transport=FakeTransport.for_case("healthy"), api_key=DUMMY_API_KEY,
            retries=0, sleep=lambda _seconds: None, today=date(2026, 8, 17),
        )
        settings = {
            "run_id": "empty-csv", "geo": "tier1", "vertical": "standard", "currency": "USD",
            "country_code": "US", "language_code": "en", "horizon_months": 12,
            "monotonicity": True, "backlink_sample_limit": 100,
            "top_pages_limit": 25, "organic_keywords_limit": 25,
            "remaining_units": 1_000_000_000,
            # An explicit empty argument overrides this list; it must NOT become
            # None and accidentally fall back to these three unapproved rivals.
            "competitors": value if from_settings else ["a.example", "b.example", "c.example"],
        }
        result = collect(
            "client.example", None if from_settings else value, settings,
            source=source, out_path=tmp_path / "raw.json", ahrefs_date=date(2026, 8, 17),
        )
    assert result.status is ResultStatus.FAILED
    assert result.failure == approval.FAILURE_COMPETITOR_APPROVAL
    assert result.document is None
    assert not (tmp_path / "raw.json").exists()
    assert (tmp_path / approval.CANDIDATE_CHECKPOINT_NAME).is_file()
    assert [item["call"] for item in result.call_log if item["call"] != "preflight"] == [
        "organic_competitors",
    ]
    assert source.paid_calls == 1


def test_auto_guard_does_not_delegate_when_discovery_was_never_attempted() -> None:
    calls = []
    source = SimpleNamespace(domain_rating=lambda *_a, **_kw: calls.append("paid subject"))
    guard = approval._CandidateDiscoveryGuard(source)
    with pytest.raises(CollectIncompleteError) as raised:
        guard.domain_rating("client.example")
    assert raised.value.kind == approval.FAILURE_COMPETITOR_APPROVAL
    assert not guard.discovery_attempted
    assert calls == []


def _offline_settings() -> dict[str, Any]:
    return {
        "run_id": "empty-csv-offline", "geo": "tier1", "vertical": "standard", "currency": "USD",
        "country_code": "US", "language_code": "en", "horizon_months": 12,
        "monotonicity": True, "backlink_sample_limit": 100,
        "top_pages_limit": 25, "organic_keywords_limit": 25,
        "remaining_units": 1_000_000_000,
    }


def _collect_offline(source: Any, value: str, out_path: Path) -> Any:
    with block_sockets():
        # Prove the socket guard is armed for this run: no live or paid call is
        # reachable, and the fixture sources carry no transport at all.
        with pytest.raises(SocketBlockedError):
            socket.socket()
        return collect(
            "client.example", value, _offline_settings(),
            source=source, out_path=out_path, ahrefs_date=date(2026, 8, 17),
        )


@pytest.mark.parametrize("value", BLANK_CSV_FORMS)
@pytest.mark.parametrize("case", ["fixture_healthy", "default_source"])
def test_blank_csv_auto_selects_offline_demo_competitors(
    tmp_path: Path, value: str, case: str,
) -> None:
    """A non-client-capable source publishes auto-selected competitors.

    There is no SA-04 guard without client capability, so a blank CSV now runs
    automatic selection instead of an explicit empty list. Literal oracles, not
    values re-derived from the collector.
    """
    source = FixtureSource("healthy", raw_path=None) if case == "fixture_healthy" else None
    out_path = tmp_path / "raw.json"
    result = _collect_offline(source, value, out_path)

    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.failure is None
    document = result.document
    assert document is not None
    assert document["competitor_count"] == 3
    assert [item["domain"] for item in document["competitors"]] == [
        "directory-hub.example", "rival-a.example", "rival-b.example",
    ]
    assert [item["selection"] for item in document["competitors"]] == [
        "auto_visibility", "auto_visibility", "auto_visibility",
    ]
    assert [item["code"] for item in document["diagnostics"]] == [
        "API_PARTIAL_DATA", "MISSING_DOMAIN_AGE", "MISSING_INDEXED_PAGES",
    ]
    assert [item["domain"] for item in document["competitor_candidates"]] == [
        "directory-hub.example", "rival-a.example", "rival-b.example", "rival-c.example",
        "rival-d.example", "rival-e.example", "rival-f.example", "news-portal.example",
    ]
    assert result.extra_homepage_ur_calls == 3
    assert out_path.is_file()
    assert json.loads(out_path.read_text(encoding="utf-8")) == json.loads(json.dumps(document))
    assert not (tmp_path / approval.CANDIDATE_CHECKPOINT_NAME).exists()


@pytest.mark.parametrize("value", BLANK_CSV_FORMS)
def test_blank_csv_auto_selection_keeps_insufficient_competitors_on_partial_fixture(
    tmp_path: Path, value: str,
) -> None:
    """The partial fixture yields one auto-selected rival, still under the floor."""
    out_path = tmp_path / "raw.json"
    result = _collect_offline(FixtureSource("partial", raw_path=None), value, out_path)

    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    document = result.document
    assert document is not None
    assert document["competitor_count"] == 1
    assert [item["domain"] for item in document["competitors"]] == ["rival-a.example"]
    assert [item["selection"] for item in document["competitors"]] == ["auto_visibility"]
    assert [item["code"] for item in document["diagnostics"]] == [
        "INSUFFICIENT_COMPETITORS", "API_PARTIAL_DATA",
        "MISSING_DOMAIN_AGE", "MISSING_INDEXED_PAGES",
    ]
    assert document["diagnostics"][0]["detail"] == "got 1, calibration is 3..6"
    assert [item["domain"] for item in document["competitor_candidates"]] == ["rival-a.example"]
    assert out_path.is_file()
    assert json.loads(out_path.read_text(encoding="utf-8")) == json.loads(json.dumps(document))
