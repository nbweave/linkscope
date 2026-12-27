# -*- coding: utf-8 -*-
"""SA-04 regressions for the competitor suitability approval boundary."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from linkscope.collect.approval import (
    CANDIDATE_CHECKPOINT_NAME,
    FAILURE_COMPETITOR_APPROVAL,
)
from linkscope.modules.collect import collect
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    ENDPOINTS,
    FakeTransport,
    block_sockets,
)

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
AHREFS_DAY = date(2026, 8, 17)


@pytest.fixture(autouse=True)
def _offline() -> None:
    with block_sockets():
        yield


def _settings(**overrides: object) -> dict:
    base = {
        "run_id": "sa04-test",
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "language_code": "en",
        "horizon_months": 12,
        "monotonicity": True,
        # Live/client-capable collection must never infer these depths.
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        # Keep this contract test independent from fixture balance changes.
        "remaining_units": 1_000_000_000,
    }
    base.update(overrides)
    return base


def _source(
    *,
    case: str = "healthy",
    transport: FakeTransport | None = None,
) -> AhrefsSource:
    return AhrefsSource(
        transport=transport or FakeTransport.for_case(case),
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )


def _checkpoint(path: Path) -> dict:
    return json.loads((path / CANDIDATE_CHECKPOINT_NAME).read_text(encoding="utf-8"))


def _operational_calls(result: object) -> list[dict]:
    return [
        row
        for row in getattr(result, "call_log", ())
        if row.get("kind") != "preflight"
    ]


def _assert_free_preflight_then(
    transport: FakeTransport, expected_paid_path: str
) -> None:
    assert [call["path"] for call in transport.calls] == [
        ENDPOINTS["limits-and-usage"].path,
        expected_paid_path,
    ]


def test_auto_discovery_stops_after_candidate_pool_before_subject_wave(
    tmp_path: Path,
) -> None:
    source = _source()
    raw_path = tmp_path / "raw.json"

    result = collect(
        CLIENT,
        None,
        _settings(),
        source=source,
        out_path=raw_path,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_COMPETITOR_APPROVAL
    assert result.document is None
    assert result.error is not None
    assert "operator suitability approval" in result.error
    assert not raw_path.exists()

    # The discovery query itself may be paid. SA-04's hard boundary is that no
    # underlying client admission/domain metric or competitor wave may start.
    assert _operational_calls(result) == [
        {"subject": CLIENT, "call": "organic_competitors"}
    ]
    assert len([row for row in result.call_log if row.get("kind") == "preflight"]) == 1
    assert source.paid_calls == 1
    assert [row.endpoint for row in source.ledger] == ["organic-competitors"]

    checkpoint = _checkpoint(tmp_path)
    assert checkpoint["approval_required"] is True
    assert checkpoint["candidate_response_complete"] is True
    assert checkpoint["client_domain"] == CLIENT
    assert checkpoint["required_approved_count"] == {"min": 3, "max": 6}
    assert checkpoint["candidate_count"] == len(checkpoint["candidates"])
    assert checkpoint["candidate_count"] > 6
    assert len({row["domain"] for row in checkpoint["candidates"]}) == checkpoint[
        "candidate_count"
    ]
    assert "new outdir or --force" in checkpoint["operator_action"]


def test_large_candidate_pool_is_not_silently_promoted_or_truncated(
    tmp_path: Path,
) -> None:
    source = _source()

    result = collect(
        CLIENT,
        None,
        _settings(),
        source=source,
        out_path=tmp_path / "raw.json",
        n_select=3,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.document is None
    domains = [row["domain"] for row in _checkpoint(tmp_path)["candidates"]]
    # n_select is no longer an approval decision. The complete returned pool is
    # retained so an operator can judge suitability rather than rubber-stamping
    # the first three visibility rows. The fixture deliberately includes two
    # high-visibility but potentially unsuitable non-peer candidates.
    assert set(RIVALS3).issubset(domains)
    assert "directory-hub.example" in domains
    assert "news-portal.example" in domains
    assert len(domains) > 6


def test_empty_successful_candidate_pool_still_stops_before_subject_wave(
    tmp_path: Path,
) -> None:
    source = _source(case="empty")

    result = collect(
        CLIENT,
        None,
        _settings(),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.failure == FAILURE_COMPETITOR_APPROVAL
    assert result.document is None
    assert _operational_calls(result) == [
        {"subject": CLIENT, "call": "organic_competitors"}
    ]
    assert len([row for row in result.call_log if row.get("kind") == "preflight"]) == 1
    checkpoint = _checkpoint(tmp_path)
    assert checkpoint["candidate_response_complete"] is True
    assert checkpoint["candidate_count"] == 0
    assert checkpoint["candidates"] == []


def test_partial_discovery_cannot_fall_through_to_client_admission(
    tmp_path: Path,
) -> None:
    transport = FakeTransport.for_case("healthy")
    organic_path = ENDPOINTS["organic-competitors"].path
    transport.override(
        "GET",
        organic_path,
        status_code=404,
        body={"error": "organic competitors unavailable"},
    )
    source = _source(transport=transport)

    result = collect(
        CLIENT,
        None,
        _settings(),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    # Collector semantics classify 404 as partial data, so the approval proxy
    # must already be armed by the *attempt*, not only by a successful response.
    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_COMPETITOR_APPROVAL
    assert result.document is None
    _assert_free_preflight_then(transport, organic_path)
    assert source.paid_calls == 0
    assert source.ledger == []
    assert DiagnosticCode.API_PARTIAL_DATA.value in {
        item["code"] for item in result.diagnostics
    }

    checkpoint = _checkpoint(tmp_path)
    assert checkpoint["candidate_response_complete"] is False
    assert checkpoint["candidate_count"] == 0
    assert checkpoint["candidates"] == []
    assert "do not treat this pool as exhaustive" in checkpoint["operator_action"]


def test_fatal_discovery_failure_keeps_provider_failure_semantics(
    tmp_path: Path,
) -> None:
    transport = FakeTransport.for_case("healthy")
    organic_path = ENDPOINTS["organic-competitors"].path
    transport.override(
        "GET",
        organic_path,
        status_code=500,
        body={"error": "provider down"},
    )
    source = _source(transport=transport)

    result = collect(
        CLIENT,
        None,
        _settings(),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure != FAILURE_COMPETITOR_APPROVAL
    assert result.document is None
    _assert_free_preflight_then(transport, organic_path)
    assert not (tmp_path / CANDIDATE_CHECKPOINT_NAME).exists()


def test_explicit_approved_competitors_keep_existing_collection_path(
    tmp_path: Path,
) -> None:
    source = _source()
    raw_path = tmp_path / "raw.json"
    stale_checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    stale_checkpoint.write_text('{"approval_required": true}\n', encoding="utf-8")

    result = collect(
        CLIENT,
        RIVALS3,
        _settings(),
        source=source,
        out_path=raw_path,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.ok
    assert result.document is not None
    assert [row["domain"] for row in result.document["competitors"]] == list(RIVALS3)
    assert all(
        row["selection"] == "client_list"
        for row in result.document["competitors"]
    )
    assert raw_path.is_file()
    assert not stale_checkpoint.exists()
    assert source.paid_calls > 1


def test_launch_validation_before_approval_preserves_pending_checkpoint(
    tmp_path: Path,
) -> None:
    source = _source()
    checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    checkpoint.write_text('{"approval_required": true}\n', encoding="utf-8")

    result = collect(
        CLIENT,
        RIVALS3,
        _settings(country_code=None),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert source.paid_calls == 0
    assert checkpoint.exists()


def test_explicit_input_consumes_checkpoint_before_later_provider_failure(
    tmp_path: Path,
) -> None:
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        ENDPOINTS["domain-rating"].path,
        status_code=500,
        body={"error": "provider down after approval admission"},
    )
    source = _source(transport=transport)
    checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    checkpoint.write_text('{"approval_required": true}\n', encoding="utf-8")

    result = collect(
        CLIENT,
        RIVALS3,
        _settings(),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure != FAILURE_COMPETITOR_APPROVAL
    _assert_free_preflight_then(transport, ENDPOINTS["domain-rating"].path)
    assert transport.calls[1]["params"]["target"] == CLIENT
    assert not (tmp_path / "raw.json").exists()
    assert not checkpoint.exists()


def test_failed_auto_refresh_removes_stale_checkpoint_before_paid_call(
    tmp_path: Path,
) -> None:
    source = _source()
    checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    checkpoint.write_text('{"stale": true}\n', encoding="utf-8")

    result = collect(
        CLIENT,
        None,
        _settings(remaining_units=0),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure == "preflight"
    assert source.paid_calls == 0
    assert not checkpoint.exists()


def test_pipeline_auto_mode_exposes_checkpoint_but_no_stage_artifact(
    tmp_path: Path,
) -> None:
    source = _source()

    result = run_pipeline(
        CLIENT,
        None,
        _settings(),
        outdir=tmp_path,
        source=source,
    )

    assert result.status is ResultStatus.FAILED
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert result.ran == ("collect",)
    assert result.error is not None
    assert CANDIDATE_CHECKPOINT_NAME in result.error
    assert (tmp_path / CANDIDATE_CHECKPOINT_NAME).is_file()
    assert not (tmp_path / "raw.json").exists()
    assert not (tmp_path / "classified.json").exists()
    assert not (tmp_path / "analysis.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert source.paid_calls == 1


def test_pipeline_rejects_fewer_than_three_approved_before_source_call(
    tmp_path: Path,
) -> None:
    source = _source()

    result = run_pipeline(
        CLIENT,
        ["rival-a.example", "rival-b.example"],
        _settings(),
        outdir=tmp_path,
        source=source,
    )

    assert result.status is ResultStatus.FAILED
    assert "competitors must contain 3..6 unique domains" in str(result.error)
    assert result.ran == ()
    assert source.paid_calls == 0
    assert not (tmp_path / CANDIDATE_CHECKPOINT_NAME).exists()
