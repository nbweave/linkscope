# -*- coding: utf-8 -*-
"""Direct module-1 falsifiers for the SA-04 approval floor.

The pipeline validates competitor count before constructing a source, but
``linkscope.modules.collect.collect`` is also a stable public facade. These tests
ensure that a direct client-capable call cannot bypass the 3-domain approval
floor or consume a pending candidate-review checkpoint with an invalid list.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Iterator

import pytest

from linkscope.collect.approval import (
    CANDIDATE_CHECKPOINT_NAME,
    FAILURE_COMPETITOR_APPROVAL,
)
from linkscope.modules.collect import collect
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, block_sockets

CLIENT = "client.example"
AHREFS_DAY = date(2026, 8, 17)


@pytest.fixture(autouse=True)
def _offline() -> Iterator[None]:
    with block_sockets():
        yield


def _source() -> AhrefsSource:
    return AhrefsSource(
        transport=FakeTransport.for_case("healthy"),
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )


def _settings(**overrides: object) -> dict:
    base = {
        "run_id": "sa04-direct-test",
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "language_code": "en",
        "horizon_months": 12,
        "monotonicity": True,
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "remaining_units": 1_000_000_000,
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("from_settings", [False, True])
def test_direct_collect_rejects_insufficient_explicit_approval_before_source_call(
    tmp_path: Path,
    from_settings: bool,
) -> None:
    source = _source()
    checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    checkpoint.write_text('{"approval_required": true}\n', encoding="utf-8")

    # Duplicate input intentionally normalizes to only two unique approved
    # rivals. The client itself is also excluded from the approval count.
    values = [
        "rival-a.example",
        "rival-a.example",
        "rival-b.example",
        CLIENT,
    ]
    settings = _settings(competitors=values) if from_settings else _settings()
    result = collect(
        CLIENT,
        None if from_settings else values,
        settings,
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure == FAILURE_COMPETITOR_APPROVAL
    assert result.document is None
    assert "approved competitors must contain 3..6 unique domains" in str(result.error)
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in {
        item["code"] for item in result.diagnostics
    }

    # Count validation is an admission gate, not a post-collection warning.
    assert source.paid_calls == 0
    assert source.ledger == []
    assert not (tmp_path / "raw.json").exists()

    # An invalid explicit list has not answered the operator-review task.
    assert checkpoint.is_file()


def test_approval_floor_does_not_preempt_invalid_client_url(tmp_path: Path) -> None:
    source = _source()
    checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    checkpoint.write_text('{"approval_required": true}\n', encoding="utf-8")

    result = collect(
        "",
        ["rival-a.example"],
        _settings(),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure != FAILURE_COMPETITOR_APPROVAL
    assert result.error == "client URL is empty"
    assert source.paid_calls == 0
    assert checkpoint.is_file()


def test_approval_floor_does_not_preempt_invalid_settings(tmp_path: Path) -> None:
    source = _source()
    checkpoint = tmp_path / CANDIDATE_CHECKPOINT_NAME
    checkpoint.write_text('{"approval_required": true}\n', encoding="utf-8")

    result = collect(
        CLIENT,
        ["rival-a.example"],
        _settings(currency=""),
        source=source,
        out_path=tmp_path / "raw.json",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure != FAILURE_COMPETITOR_APPROVAL
    assert result.error == "settings.currency is required"
    assert source.paid_calls == 0
    assert checkpoint.is_file()


def test_approval_floor_does_not_preempt_invalid_named_source() -> None:
    # Named strings are a runner contract. The stable module-1 facade accepts
    # already-resolved MetricSource objects, so SA-04 must not turn its existing
    # source-validation error into an unrelated competitor-approval outcome.
    result = collect(
        CLIENT,
        ["rival-a.example"],
        _settings(),
        source="ahrefs",
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert result.failure != FAILURE_COMPETITOR_APPROVAL
    assert "source must be a MetricSource" in str(result.error)
