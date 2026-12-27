# -*- coding: utf-8 -*-
"""Exact RD_NS source boundary added after SA-02 and SA-03 integration."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any, Mapping

import pytest

from linkscope.budget.units import RowLimits
from linkscope.modules.analysis import analyze
from linkscope.modules.collect import collect
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.ahrefs import COST_KEY_REFDOMAINS_EXACT, AhrefsSource
from linkscope.sources.base import ExactNonSpamRefdomains
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    TransportResponse,
)

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")


def _collect_and_classify(tmp_path: Path) -> tuple[dict, dict]:
    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        outdir=tmp_path,
        source="fixture",
        geo="tier1",
        vertical="standard",
        country_code="US",
        stop_after="classify",
    )
    assert result.status is not ResultStatus.FAILED
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    classified = json.loads(
        (tmp_path / "classified.json").read_text(encoding="utf-8")
    )
    return raw, classified


def test_healthy_fixture_declares_exact_population_independently_of_sample(
    tmp_path: Path,
) -> None:
    raw, classified = _collect_and_classify(tmp_path)
    metric = raw["client"]["metrics"]["referring_domains_non_spam"]
    historical = raw["client"]["metrics"][
        "referring_domains_non_spam_year_ago"
    ]
    sample_non_spam = len(
        {
            row["donor_domain"]
            for row in classified["donors"]
            if row["subject_domain"] == CLIENT and not row.get("is_spam")
        }
    )
    assert metric == {
        "available": True,
        "value": 160,
        "basis": "exact_population",
        "source": "synthetic_fixture_declared",
    }
    assert historical["value"] == 125
    assert metric["value"] != sample_non_spam

    analysis = analyze(raw, classified).schema
    current = analysis["client"]["metrics"]["referring_domains_non_spam"]
    growth = analysis["client"]["metrics"][
        "referring_domains_non_spam_growth_year"
    ]
    assert current["value"] == 160
    assert growth["value"] == 35


def test_unprovenanced_nonspam_metric_is_not_promoted(tmp_path: Path) -> None:
    raw, classified = _collect_and_classify(tmp_path)
    for subject in [raw["client"], *raw["competitors"]]:
        subject["metrics"]["referring_domains_non_spam"] = 4
        subject["metrics"].pop("referring_domains_non_spam_year_ago", None)

    analysis = analyze(raw, classified).schema
    client_metric = analysis["client"]["metrics"][
        "referring_domains_non_spam"
    ]
    competitor_average = analysis["averages"]["referring_domains_non_spam"]
    assert client_metric["available"] is False
    assert competitor_average["available"] is False


def test_exact_population_evidence_rejects_negative_counts() -> None:
    try:
        ExactNonSpamRefdomains(
            target=CLIENT,
            current=-1,
            year_ago=0,
            source="hostile",
        )
    except ValueError as exc:
        assert "non-negative" in str(exc)
    else:  # pragma: no cover - explicit falsifier
        raise AssertionError("negative exact population was accepted")


def test_analysis_rejects_malformed_exact_population_provenance(
    tmp_path: Path,
) -> None:
    raw, classified = _collect_and_classify(tmp_path)
    for mutation in (
        {"available": False},
        {"value": -1},
        {"value": 1.5},
        {"basis": "sample"},
        {"source": ""},
    ):
        candidate = copy.deepcopy(raw)
        candidate_metric = candidate["client"]["metrics"][
            "referring_domains_non_spam"
        ]
        candidate_metric.update(mutation)
        analysis = analyze(candidate, classified).schema
        assert analysis["client"]["metrics"][
            "referring_domains_non_spam"
        ]["available"] is False


def test_exact_population_target_must_match_subject(tmp_path: Path) -> None:
    class WrongTargetFixture(FixtureSource):
        def exact_non_spam_refdomains(
            self,
            target: str,
            *,
            today=None,
            year_ago=None,
        ) -> ExactNonSpamRefdomains:
            del target, today, year_ago
            return ExactNonSpamRefdomains(
                target="wrong.example",
                current=10,
                year_ago=8,
                source="hostile_fixture",
            )

    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        outdir=tmp_path,
        source=WrongTargetFixture(),
        geo="tier1",
        vertical="standard",
        country_code="US",
        stop_after="collect",
    )
    assert result.status is ResultStatus.FAILED
    assert not (tmp_path / "raw.json").exists()


# --- live acquisition path (exact non-spam G from a live source) ---------------

AHREFS_DAY = date(2026, 2, 1)
AHREFS_RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")


def _collect_with_ahrefs(
    *,
    row_budget: int,
    spam_pages: dict[str, list[list[str]]] | None = None,
) -> dict:
    """Collect over the recorded healthy case with a scripted spam enumeration.

    ``spam_pages`` maps a subject host to the pages its refdomains cursor
    returns, newest request first. A subject with no script gets one empty
    page, meaning it has no spam donors at all.
    """
    transport = FakeTransport.for_case("healthy")
    served: dict[str, int] = {}
    scripts = dict(spam_pages or {})

    def _page(params: Mapping[str, str]) -> Any:
        host = str(params.get("target") or "")
        index = served.get(host, 0)
        pages = scripts.get(host, [[]])
        page = pages[index] if index < len(pages) else []
        served[host] = index + 1
        return {"refdomains": [{"domain": name} for name in page]}

    original = transport.request

    def _request(method, path, *, params=None, headers=None, timeout=None):
        if str(path).rstrip("/").endswith("refdomains") and "where" in dict(
            params or {}
        ):
            return TransportResponse(
                status_code=200,
                headers={},
                body=_page(dict(params or {})),
                url=str(path),
            )
        return original(
            method, path, params=params, headers=headers, timeout=timeout
        )

    transport.request = _request  # type: ignore[assignment]
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=row_budget,
    )
    result = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings={
            "run_id": "exact-nonspam-live",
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
            "preflight_unknown": "skip",
        },
        source=source,
        ahrefs_date=AHREFS_DAY,
    )
    assert result.status is not ResultStatus.FAILED, result.error
    assert result.document is not None
    return result.document


def test_live_collect_without_budget_publishes_no_exact_metric() -> None:
    raw = _collect_with_ahrefs(row_budget=0)
    for profile in (raw["client"], *raw["competitors"]):
        assert "referring_domains_non_spam" not in profile["metrics"]
        assert "referring_domains_non_spam_year_ago" not in profile["metrics"]


def test_live_collect_with_budget_publishes_exact_population_complement() -> None:
    raw = _collect_with_ahrefs(
        row_budget=5000,
        spam_pages={CLIENT: [["spam-1.example", "spam-2.example"], []]},
    )
    metrics = raw["client"]["metrics"]
    cell = metrics["referring_domains_non_spam"]
    total = metrics["referring_domains"]["value"]
    assert cell["available"] is True
    assert cell["basis"] == "exact_population"
    assert cell["source"] == "ahrefs"
    assert cell["value"] == total - 2
    # No historical snapshot exists on this endpoint, so none is invented.
    assert "referring_domains_non_spam_year_ago" not in metrics
    # The classification sample is a different, smaller population entirely.
    sample_non_spam = len(
        {
            str(row.get("root_name_source") or "")
            for row in raw["client"]["donors"]
            if row.get("is_spam") is not True
        }
    )
    assert cell["value"] != sample_non_spam


def test_live_collect_incomplete_enumeration_publishes_nothing() -> None:
    """A non-empty page following a short one is an anomaly, so nothing ships.

    The short page is already the last page that may carry rows, and the
    repeated domain would fail the duplicate check anyway; either way the
    subject publishes no exact metric rather than a partial count.
    """
    raw = _collect_with_ahrefs(
        row_budget=5000,
        spam_pages={CLIENT: [["spam-1.example"], ["spam-1.example"], []]},
    )
    assert "referring_domains_non_spam" not in raw["client"]["metrics"]


def _settings(**kwargs: Any) -> dict[str, Any]:
    base = {
        "run_id": "exact-nonspam-live",
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "language_code": "en",
        "horizon_months": 12,
        "monotonicity": True,
        "backlink_sample_limit": 5,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "remaining_units": 1_000_000_000,
        "preflight_unknown": "skip",
    }
    base.update(kwargs)
    return base


def test_experiment_e1_partial_budget_cannot_consume_early_subjects() -> None:
    """E1: When budget < sum(R), earlier subjects cannot consume rows or make vendor
    calls; the cohort is refused atomically and visible in diagnostics and telemetry."""
    transport = FakeTransport.for_case("healthy")
    refdomain_calls: list[dict[str, Any]] = []
    original_request = transport.request

    def _tracking_request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        if str(path).rstrip("/").endswith("refdomains") and "where" in dict(params or {}):
            refdomain_calls.append({"target": (params or {}).get("target"), "params": params})
            return TransportResponse(
                status_code=200,
                headers={},
                body={"refdomains": [{"domain": "spam-1.example"}]},
                url=str(path),
            )
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _tracking_request  # type: ignore[assignment]
    # Cohort: Client (180 RD) + 3 rivals (180 RD each) = 720 rows required.
    # Budget = 200: enough for Client (180), but < 720.
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=200,
    )

    result = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    # 1. Status indicates warnings due to budget refusal diagnostic
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    raw = result.document
    assert raw is not None

    # 2. ZERO vendor refdomain calls occurred for any subject
    assert len(refdomain_calls) == 0

    # 3. Diagnostic is explicitly present and uses existing vocabulary
    diags = [d for d in result.diagnostics if d.get("code") == DiagnosticCode.API_PARTIAL_DATA.value]
    assert len(diags) > 0
    budget_diag = next(d for d in diags if "budget" in str(d.get("detail", "")).lower())
    assert budget_diag is not None
    assert DUMMY_API_KEY not in str(budget_diag)

    # 4. Telemetry records refusal distinguishing from never attempted
    refusals = [
        t for t in source.ledger
        if t.endpoint == COST_KEY_REFDOMAINS_EXACT and t.failed is True
    ]
    assert len(refusals) == 1
    assert refusals[0].measured_units == 0
    assert "budget" in str(refusals[0].error).lower()

    # 5. Exact nonspam metric is absent from all subjects
    assert "referring_domains_non_spam" not in raw["client"]["metrics"]
    for rival in raw["competitors"]:
        assert "referring_domains_non_spam" not in rival["metrics"]


@pytest.mark.parametrize("n_competitors", [3, 6])
def test_experiment_e2_atomic_admission_at_sum_r(n_competitors: int) -> None:
    """E2: At row budget exactly sum(R), every subject yields exact current non-spam
    evidence regardless of completion order and concurrency."""
    competitors = [f"rival-{c}.example" for c in ("a", "b", "c", "d", "e", "f")[:n_competitors]]
    all_subjects = [CLIENT, *competitors]
    required_rows = 140 * len(all_subjects)

    transport = FakeTransport.for_case("healthy")
    transport.supports_concurrent_requests = True  # type: ignore[attr-defined]
    refdomain_targets_called: list[str] = []
    original_request = transport.request

    def _tracking_request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        if str(path).rstrip("/").endswith("refdomains") and "where" in dict(params or {}):
            refdomain_targets_called.append(str((params or {}).get("target") or ""))
            return TransportResponse(
                status_code=200,
                headers={},
                body={"refdomains": []},
                url=str(path),
            )
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _tracking_request  # type: ignore[assignment]
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=required_rows,
    )

    result = collect(
        CLIENT,
        competitors,
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is not ResultStatus.FAILED
    raw = result.document
    assert raw is not None

    # Every subject got exact non-spam metric
    assert raw["client"]["metrics"]["referring_domains_non_spam"]["value"] == 140
    assert raw["client"]["metrics"]["referring_domains_non_spam"]["basis"] == "exact_population"
    for rival in raw["competitors"]:
        assert rival["metrics"]["referring_domains_non_spam"]["value"] == 140
        assert rival["metrics"]["referring_domains_non_spam"]["available"] is True

    # Every subject made refdomain calls
    for subj in all_subjects:
        assert subj in refdomain_targets_called

    # Zero failed exact entries in ledger
    assert not any(t.endpoint == COST_KEY_REFDOMAINS_EXACT and t.failed for t in source.ledger)


@pytest.mark.parametrize("n_competitors", [3, 6])
def test_experiment_e3_atomic_refusal_at_sum_r_minus_one(n_competitors: int) -> None:
    """E3: At sum(R) - 1, zero exact refdomains vendor calls occur and the refusal
    is durable and visible in diagnostics and telemetry without credential material."""
    competitors = [f"rival-{c}.example" for c in ("a", "b", "c", "d", "e", "f")[:n_competitors]]
    all_subjects = [CLIENT, *competitors]
    required_rows = 140 * len(all_subjects)

    transport = FakeTransport.for_case("healthy")
    refdomain_calls: list[dict[str, Any]] = []
    original_request = transport.request

    def _tracking_request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        if str(path).rstrip("/").endswith("refdomains") and "where" in dict(params or {}):
            refdomain_calls.append(dict(params or {}))
            raise AssertionError("Vendor refdomains call was made when budget was short!")
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _tracking_request  # type: ignore[assignment]
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=required_rows - 1,
    )

    result = collect(
        CLIENT,
        competitors,
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert len(refdomain_calls) == 0
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    raw = result.document
    assert raw is not None
    assert "referring_domains_non_spam" not in raw["client"]["metrics"]
    for rival in raw["competitors"]:
        assert "referring_domains_non_spam" not in rival["metrics"]

    diags = [d for d in result.diagnostics if d.get("code") == DiagnosticCode.API_PARTIAL_DATA.value]
    assert len(diags) > 0
    budget_diag = next(d for d in diags if "budget" in str(d.get("detail", "")).lower())
    assert budget_diag is not None
    assert DUMMY_API_KEY not in str(budget_diag)

    refusals = [
        t for t in source.ledger
        if t.endpoint == COST_KEY_REFDOMAINS_EXACT and t.failed is True
    ]
    assert len(refusals) == 1
    assert refusals[0].measured_units == 0
    assert "budget" in str(refusals[0].error).lower()


def test_experiment_e4_budget_zero_preserves_baseline() -> None:
    """E4: Budget zero preserves the existing request graph, manifest behavior,
    and absence of exact metrics."""
    transport = FakeTransport.for_case("healthy")
    refdomain_calls: list[dict[str, Any]] = []
    original_request = transport.request

    def _tracking_request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        if str(path).rstrip("/").endswith("refdomains") and "where" in dict(params or {}):
            refdomain_calls.append(dict(params or {}))
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _tracking_request  # type: ignore[assignment]
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=0,
    )

    result = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is not ResultStatus.FAILED
    assert len(refdomain_calls) == 0
    assert not any(t.endpoint == COST_KEY_REFDOMAINS_EXACT for t in source.ledger)
    raw = result.document
    assert raw is not None
    assert "referring_domains_non_spam" not in raw["client"]["metrics"]
    for rival in raw["competitors"]:
        assert "referring_domains_non_spam" not in rival["metrics"]


def test_edge_subject_with_zero_live_refdomains_requires_zero_vendor_calls() -> None:
    """When a subject has 0 live refdomains, exact nonspam is 0 with 0 vendor calls."""
    transport = FakeTransport.for_case("healthy")
    original_request = transport.request
    refdomain_targets: list[str] = []

    def _tracking_request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        p = dict(params or {})
        target = str(p.get("target") or "")
        if str(path).rstrip("/").endswith("backlinks-stats") and target == "rival-a.example":
            return TransportResponse(
                status_code=200,
                headers={},
                body={"metrics": {"live": 0, "live_refdomains": 0}},
                url=str(path),
            )
        if str(path).rstrip("/").endswith("refdomains") and "where" in p:
            refdomain_targets.append(target)
            return TransportResponse(
                status_code=200,
                headers={},
                body={"refdomains": []},
                url=str(path),
            )
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _tracking_request  # type: ignore[assignment]
    # Client (140) + rival-a (0) + rival-b (140) + rival-c (140) = 420 rows required.
    budget = 420
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=budget,
    )

    result = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is not ResultStatus.FAILED
    raw = result.document
    assert raw is not None

    rival_a = next(r for r in raw["competitors"] if r["domain"] == "rival-a.example")
    assert rival_a["metrics"]["referring_domains_non_spam"]["available"] is True
    assert rival_a["metrics"]["referring_domains_non_spam"]["value"] == 0
    # ZERO vendor refdomains calls made for rival-a
    assert "rival-a.example" not in refdomain_targets


def test_edge_subject_fails_backlink_stats_aborts_before_exact() -> None:
    """If one subject fails backlink_stats, collection fails and 0 exact refdomains
    calls occur for any subject."""
    transport = FakeTransport.for_case("healthy")
    original_request = transport.request
    exact_calls: list[str] = []

    def _request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        p = dict(params or {})
        target = str(p.get("target") or "")
        if str(path).rstrip("/").endswith("backlinks-stats") and target == "rival-c.example":
            return TransportResponse(
                status_code=500,
                headers={},
                body={"error": "Internal server error"},
                url=str(path),
            )
        if str(path).rstrip("/").endswith("refdomains") and "where" in p:
            exact_calls.append(target)
            return TransportResponse(status_code=200, headers={}, body={"refdomains": []}, url=str(path))
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _request  # type: ignore[assignment]
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )

    result = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.FAILED
    assert len(exact_calls) == 0


def test_edge_vendor_http_error_during_pagination_fails_closed_with_refusal_telemetry() -> None:
    """All subjects admitted (budget >= sum(R)). During spam refdomains pagination,
    rival-b receives HTTP 500 from vendor. Sibling subjects keep metrics."""
    transport = FakeTransport.for_case("healthy")
    original_request = transport.request

    def _request(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        p = dict(params or {})
        target = str(p.get("target") or "")
        if str(path).rstrip("/").endswith("refdomains") and "where" in p:
            if target == "rival-b.example":
                return TransportResponse(
                    status_code=500,
                    headers={},
                    body={"error": "Database error"},
                    url=str(path),
                )
            return TransportResponse(status_code=200, headers={}, body={"refdomains": []}, url=str(path))
        return original_request(method, path, params=params, headers=headers, timeout=timeout)

    transport.request = _request  # type: ignore[assignment]
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )

    result = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )

    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    raw = result.document
    assert raw is not None

    # Client and rival-a got metrics
    assert "referring_domains_non_spam" in raw["client"]["metrics"]
    rival_a = next(r for r in raw["competitors"] if r["domain"] == "rival-a.example")
    assert "referring_domains_non_spam" in rival_a["metrics"]

    # rival-b failed closed
    rival_b = next(r for r in raw["competitors"] if r["domain"] == "rival-b.example")
    assert "referring_domains_non_spam" not in rival_b["metrics"]

    # Telemetry records refusal for rival-b with status 500
    refusal = next(
        t for t in source.ledger
        if t.endpoint == COST_KEY_REFDOMAINS_EXACT and t.failed and t.status_code == 500
    )
    assert refusal is not None


def test_edge_telemetry_distinguishability_matrix() -> None:
    """Verify that never attempted, budget starved, and vendor rejected queries
    have distinct, deterministic representations in source.ledger."""
    # 1. Never attempted: budget == 0
    transport_never = FakeTransport.for_case("healthy")
    src_never = AhrefsSource(
        transport=transport_never,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        exact_nonspam_row_budget=0,
    )
    src_never._live_refdomains[CLIENT] = 100
    assert src_never.exact_non_spam_refdomains(CLIENT) is None
    assert not any(t.endpoint == COST_KEY_REFDOMAINS_EXACT for t in src_never.ledger)

    # 2. Budget starved / aggregate budget refusal: budget < sum(R)
    transport_starved = FakeTransport.for_case("healthy")
    src_starved = AhrefsSource(
        transport=transport_starved,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        exact_nonspam_row_budget=50,
    )
    src_starved._live_refdomains[CLIENT] = 100
    assert src_starved.exact_non_spam_refdomains(CLIENT) is None
    starved_ledger = [t for t in src_starved.ledger if t.endpoint == COST_KEY_REFDOMAINS_EXACT]
    assert len(starved_ledger) == 1
    assert starved_ledger[0].failed is True
    assert starved_ledger[0].measured_units == 0
    assert starved_ledger[0].status_code == 0
    assert "budget" in str(starved_ledger[0].error).lower()

    # 3. Vendor rejected where query (HTTP 400):
    transport_rejected = FakeTransport.for_case("healthy")
    original_req = transport_rejected.request

    def _err_req(method: str, path: str, *, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        if str(path).rstrip("/").endswith("refdomains") and "where" in dict(params or {}):
            return TransportResponse(status_code=400, headers={}, body={"error": "syntax"}, url=str(path))
        return original_req(method, path, params=params, headers=headers, timeout=timeout)

    transport_rejected.request = _err_req  # type: ignore[assignment]
    src_rejected = AhrefsSource(
        transport=transport_rejected,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=AHREFS_DAY,
        exact_nonspam_row_budget=500,
    )
    src_rejected._live_refdomains[CLIENT] = 100
    assert src_rejected.exact_non_spam_refdomains(CLIENT) is None
    rejected_ledger = [t for t in src_rejected.ledger if t.endpoint == COST_KEY_REFDOMAINS_EXACT]
    assert len(rejected_ledger) == 1
    assert rejected_ledger[0].failed is True
    assert rejected_ledger[0].status_code == 400
    assert "request refused" in str(rejected_ledger[0].error).lower()


def test_fallback_admission_without_cohort_method_supports_float_referring_domains() -> None:
    """Budgeted source without cohort method, float R values, B=sum and B=sum-1."""
    from linkscope.sources.fixture import FixtureSource

    class _FallbackSource(FixtureSource):
        def __init__(self, budget: int) -> None:
            super().__init__()
            self.exact_nonspam_row_budget = budget
            self.exact_calls: list[str] = []

        admit_exact_nonspam_cohort = None

        def exact_non_spam_refdomains(
            self,
            target: str,
            *,
            today: date | str | None = None,
            year_ago: date | str | None = None,
        ) -> Any:
            self.exact_calls.append(target)
            return super().exact_non_spam_refdomains(
                target, today=today, year_ago=year_ago
            )

    # 4 subjects in healthy fixture with referring_domains value = 180.0 each -> sum = 720.0
    # 1. At B = sum(R) = 720: admitted, 4 exact calls occur
    src_admitted = _FallbackSource(budget=720)
    res_admitted = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=src_admitted,
        ahrefs_date=AHREFS_DAY,
    )
    assert res_admitted.status is not ResultStatus.FAILED
    assert len(src_admitted.exact_calls) == 4
    raw_admitted = res_admitted.document
    assert raw_admitted is not None
    assert "referring_domains_non_spam" in raw_admitted["client"]["metrics"]

    # 2. At B = sum(R) - 1 = 719: refused, 0 exact calls occur
    src_refused = _FallbackSource(budget=719)
    res_refused = collect(
        CLIENT,
        list(AHREFS_RIVALS),
        settings=_settings(),
        source=src_refused,
        ahrefs_date=AHREFS_DAY,
    )
    assert res_refused.status is not ResultStatus.FAILED
    assert len(src_refused.exact_calls) == 0
    raw_refused = res_refused.document
    assert raw_refused is not None
    assert "referring_domains_non_spam" not in raw_refused["client"]["metrics"]
    refusal_diags = [
        d for d in res_refused.diagnostics
        if d.get("code") == DiagnosticCode.API_PARTIAL_DATA.value
        and "budget" in str(d.get("detail", "")).lower()
    ]
    assert len(refusal_diags) == 1


def test_merge_scratch_preserves_first_detail_without_concatenation() -> None:
    """_merge_scratch preserves base first-detail semantics and does not concatenate."""
    from linkscope.collect.engine import _merge_scratch
    from linkscope.collect.models import Scratch

    target = Scratch()
    target.note(
        DiagnosticCode.API_PARTIAL_DATA,
        subjects=["client.example"],
        detail="classification unique donor sample 5 of requested 100",
    )

    worker = Scratch()
    worker.note(
        DiagnosticCode.API_PARTIAL_DATA,
        subjects=["rival-a.example"],
        detail="classification unique donor sample 7 of requested 100",
    )

    _merge_scratch(target, worker)
    diags = [d for d in target.diagnostics if d.get("code") == DiagnosticCode.API_PARTIAL_DATA.value]
    assert len(diags) == 1
    # First detail preserved exactly as in base; no concatenation
    assert diags[0]["detail"] == "classification unique donor sample 5 of requested 100"
    assert diags[0]["subjects"] == ["client.example", "rival-a.example"]


def test_exact_subject_evidence_validation_precedence() -> None:
    """_validate_exact_evidence enforces strict exception type, message, and precedence."""
    from linkscope.collect.engine import _validate_exact_evidence

    profile = {
        "domain": "example.com",
        "metrics": {
            "referring_domains": {"value": 100},
            "referring_domains_year_ago": {"value": 80},
        },
    }

    # 1. Non-ExactNonSpamRefdomains -> TypeError
    with pytest.raises(TypeError, match="exact_non_spam_refdomains returned an unsupported value"):
        _validate_exact_evidence({"not": "evidence"}, "example.com", profile)

    # 2. Host mismatch -> ValueError
    bad_target = ExactNonSpamRefdomains(
        target="other.com",
        current=50,
        year_ago=40,
        basis="exact_population",
        source="ahrefs_test",
    )
    with pytest.raises(ValueError, match="exact non-spam target does not match subject"):
        _validate_exact_evidence(bad_target, "example.com", profile)

    # 3. current exceeds referring domains -> ValueError
    excessive_current = ExactNonSpamRefdomains(
        target="example.com",
        current=101,
        year_ago=40,
        basis="exact_population",
        source="ahrefs_test",
    )
    with pytest.raises(ValueError, match="exact non-spam current exceeds referring domains"):
        _validate_exact_evidence(excessive_current, "example.com", profile)

    # 4. year_ago exceeds referring domains year_ago -> ValueError
    excessive_year_ago = ExactNonSpamRefdomains(
        target="example.com",
        current=50,
        year_ago=81,
        basis="exact_population",
        source="ahrefs_test",
    )
    with pytest.raises(ValueError, match="exact non-spam year_ago exceeds referring domains"):
        _validate_exact_evidence(excessive_year_ago, "example.com", profile)

    # 5. Valid evidence passes through
    valid = ExactNonSpamRefdomains(
        target="example.com",
        current=50,
        year_ago=40,
        basis="exact_population",
        source="ahrefs_test",
    )
    assert _validate_exact_evidence(valid, "example.com", profile) is valid


def test_exact_nonspam_phase_aux_discard_and_error_handling() -> None:
    """_run_exact_nonspam_phase properly triggers aux_session discard and normalizes failures."""
    from linkscope.collect.constants import FAILURE_CREDENTIALS, FAILURE_INCOMPLETE
    from linkscope.collect.engine import _run_exact_nonspam_phase
    from linkscope.collect.models import CollectIncompleteError, CollectSourceError, Scratch

    class _MockAuxSession:
        def __init__(self) -> None:
            self.discarded = False

        def discard(self) -> None:
            self.discarded = True

    class _FailingSource:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def exact_non_spam_refdomains(self, *args: Any, **kwargs: Any) -> Any:
            raise self.exc

    profile = {"domain": "client.example"}
    on = date(2026, 9, 3)
    year_ago = date(2025, 9, 3)

    # 1. CollectIncompleteError discards aux_session and returns failed result with exc.kind
    aux1 = _MockAuxSession()
    scratch1 = Scratch()
    src_inc = _FailingSource(CollectIncompleteError("client.example", "exact", "incomplete msg", kind=FAILURE_INCOMPLETE))
    res1 = _run_exact_nonspam_phase(
        src_inc,  # type: ignore[arg-type]
        [profile],
        on=on,
        year_ago=year_ago,
        scratch=scratch1,
        commit_telemetry=None,
        aux_session=aux1,
        run_id="run-1",
    )
    assert aux1.discarded is True
    assert res1 is not None
    assert res1.run_id == "run-1"
    assert "incomplete msg" in (res1.error or "")
    assert res1.failure == FAILURE_INCOMPLETE

    # 2. CollectSourceError discards aux_session and returns FAILURE_CREDENTIALS
    aux2 = _MockAuxSession()
    scratch2 = Scratch()
    src_src = _FailingSource(CollectSourceError("cred failure"))
    res2 = _run_exact_nonspam_phase(
        src_src,  # type: ignore[arg-type]
        [profile],
        on=on,
        year_ago=year_ago,
        scratch=scratch2,
        commit_telemetry=None,
        aux_session=aux2,
        run_id="run-2",
    )
    assert aux2.discarded is True
    assert res2 is not None
    assert res2.run_id == "run-2"
    assert res2.failure == FAILURE_CREDENTIALS

    # 3. Successful phase leaves aux_session untouched and returns None
    class _SuccessSource:
        def exact_non_spam_refdomains(self, *args: Any, **kwargs: Any) -> Any:
            return None

    aux3 = _MockAuxSession()
    scratch3 = Scratch()
    res3 = _run_exact_nonspam_phase(
        _SuccessSource(),  # type: ignore[arg-type]
        [profile],
        on=on,
        year_ago=year_ago,
        scratch=scratch3,
        commit_telemetry=None,
        aux_session=aux3,
        run_id="run-3",
    )
    assert aux3.discarded is False
    assert res3 is None
