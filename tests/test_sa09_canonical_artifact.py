# -*- coding: utf-8 -*-
"""SA-09 canonical offline artifact and structural competitor-count matrix.

The canonical run deliberately uses a composed (not inherited) FixtureSource.
That keeps every data read offline while exercising the injected-source
provenance and the normal seven-stage pipeline.  The assertions are contract
invariants, not another copy of the stakeholder-owned numeric oracle.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator, Sequence

import openpyxl
import pytest

from linkscope.pipeline.report_binding import (
    REPORT_BINDING_NAME,
    is_valid_bound_report,
)
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.reporting.contracts import SHEET_ANALYSIS, SHEET_NAMES
from linkscope.reporting.workbook import validate_saved_report_workbook
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

pytestmark = pytest.mark.e2e

CLIENT = "client.example"
RIVALS = tuple(f"rival-{letter}.example" for letter in "abcdef")
STAMP = "2026-08-25T12:00:00Z"
STAGE_FILES = (
    "raw.json",
    "classified.json",
    "analysis.json",
    "tariffs.json",
    "forecast.json",
    "plan.json",
    "report.xlsx",
)
PAGE_URLS = (
    "https://client.example/",
    "https://client.example/widgets",
    "https://client.example/guide",
    "https://client.example/pricing",
)


class ComposedFixtureSource:
    """Test-local healthy/manual fixture adapter outside FixtureSource's MRO."""

    def __init__(self, inner: FixtureSource | None = None) -> None:
        self._inner = inner or FixtureSource("healthy")

    def domain_rating(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.domain_rating(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        try:
            inner = self.__dict__["_inner"]
        except KeyError as exc:  # pragma: no cover - defensive during introspection
            raise AttributeError(name) from exc
        return getattr(inner, name)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _settings(competitors: Sequence[str]) -> dict[str, Any]:
    domains = (CLIENT, *competitors)
    return {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "client_budget": {
            "amount": "500",
            "currency": "USD",
            "period": "month",
        },
        "monotonicity": True,
        "horizon": 12,
        "delivery_level": "offline_handoff",
        "country_code": "US",
        "region": "California",
        "language_code": "en",
        "priority_pages": ["https://client.example/"],
        "anchor_wishes": ["brand"],
        "excluded_link_types": [],
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "domain_ages": {
            domain: 2 + index for index, domain in enumerate(domains)
        },
        "indexed_pages": {
            domain: 100 + index * 50 for index, domain in enumerate(domains)
        },
        "tariff_targets": {
            "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
        },
        # Write the source-parity choice explicitly; it is also the default.
        "achievable_mode": "if",
    }


def _page_checks() -> list[dict[str, Any]]:
    return [
        {
            "url": url,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "redirect_target": None,
            "checked_at": STAMP,
        }
        for url in PAGE_URLS
    ]


def _run(
    outdir: Path,
    competitors: Sequence[str],
    *,
    source: ComposedFixtureSource | None = None,
    reference_mode: bool = False,
) -> PipelineResult:
    return run_pipeline(
        CLIENT,
        list(competitors),
        _settings(competitors),
        outdir=outdir,
        source=source or ComposedFixtureSource(),
        page_checks=_page_checks(),
        delivery_level="offline_handoff",
        reference_mode=reference_mode,
    )


def _all_first_month_rows(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for tariff in plan["first_month"].values()
        for row in tariff["rows"]
    ]


def _formula_coordinates(workbook: openpyxl.Workbook) -> list[str]:
    return [
        f"{sheet.title}!{cell.coordinate}"
        for sheet in workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
        or (isinstance(cell.value, str) and cell.value.startswith("="))
    ]


def test_canonical_n3_offline_artifact_covers_source_contract(tmp_path: Path) -> None:
    competitors = RIVALS[:3]
    result = _run(tmp_path, competitors)

    assert os.environ.get("AHREFS_API_KEY") is None
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.delivery_level == "offline_handoff"
    assert result.ran == (
        "collect",
        "classify",
        "analyze",
        "tariffs",
        "forecast",
        "plan",
        "report",
    )
    assert result.report_path is None
    assert result.provisional_report_path == tmp_path / "report.xlsx"
    assert result.withheld_reasons == (
        "SOURCE_PROVENANCE_UNVERIFIED",
        "SOURCE_ALIGNMENT_INCOMPLETE",
    )
    assert all((tmp_path / name).is_file() for name in STAGE_FILES)
    assert (tmp_path / "run-manifest.json").is_file()
    assert (tmp_path / REPORT_BINDING_NAME).is_file()

    manifest = _load(tmp_path / "run-manifest.json")
    inputs = manifest["input"]
    assert inputs["competitor_selection"] == "explicit"
    assert inputs["competitors"] == list(competitors)
    assert inputs["delivery_level"] == "offline_handoff"
    collect_settings = inputs["settings"]["collect"]
    assert collect_settings["geography"] == {
        "price_geo": "tier1",
        "country_code": "US",
        "region": "California",
        "language_code": "en",
    }
    assert collect_settings["priority_pages"] == ["https://client.example/"]
    assert collect_settings["anchor_wishes"] == ["brand"]
    assert collect_settings["excluded_link_types"] == []
    assert collect_settings["backlink_sample_limit"] == 100
    assert collect_settings["top_pages_limit"] == 25
    assert collect_settings["organic_keywords_limit"] == 25
    assert inputs["settings"]["forecast"]["achievable_mode"] == "if"
    assert inputs["settings"]["tariff"]["client_budget"] == {
        "amount": "500",
        "currency": "USD",
        "period": "month",
    }

    raw = _load(tmp_path / "raw.json")
    analysis = _load(tmp_path / "analysis.json")
    for raw_subject, analyzed_subject in zip(
        (raw["client"], *raw["competitors"]),
        (analysis["client"], *analysis["competitors"]),
        strict=True,
    ):
        exact = raw_subject["metrics"]["referring_domains_non_spam"]
        sample_nonspam = sum(
            not bool(donor.get("is_spam")) for donor in raw_subject["donors"]
        )
        assert exact["basis"] == "exact_population"
        assert exact["source"] == "synthetic_fixture_declared"
        assert exact["value"] > sample_nonspam
        assert analyzed_subject["metrics"]["referring_domains_non_spam"] == {
            "available": True,
            "value": float(exact["value"]),
        }

    shares = analysis["type_shares"]
    subjects = (shares["with_spam"]["client"], *shares["with_spam"]["competitors"])
    for subject in subjects:
        # D3: the showcase basis partitions the complete sample by primary
        # category. Spam is an independent overlay over the same denominator.
        total = sum(item["share"] for item in subject["categories"].values())
        assert total == pytest.approx(1.0)
        assert 0.0 <= subject["spam"]["share"] <= 1.0
    subjects = (
        shares["without_spam"]["client"],
        *shares["without_spam"]["competitors"],
    )
    for subject in subjects:
        assert sum(
            item["share"] for item in subject["categories"].values()
        ) == pytest.approx(1.0)

    tariffs = _load(tmp_path / "tariffs.json")
    assert tariffs["target_mapping"] == {
        "mode": "operator_exact",
        "complete": True,
        "target_input_sha256": tariffs["target_mapping"]["target_input_sha256"],
        "delivery_authority": True,
        "unresolved_decisions": [],
    }
    assert len(tariffs["target_mapping"]["target_input_sha256"]) == 64

    plan = _load(tmp_path / "plan.json")
    rows = _all_first_month_rows(plan)
    assert rows
    assert all(
        row["check_status"] == "passed"
        and row["response_code"] == 200
        and row["indexable"] is True
        and row["has_redirect"] is False
        and row["checked_at"] == STAMP
        for row in rows
    )
    assert all(block["rows"] for block in plan["first_month"].values())
    assert any(row["url"] == "https://client.example/" for row in rows)

    workbook_path = tmp_path / "report.xlsx"
    assert validate_saved_report_workbook(workbook_path) is None
    assert is_valid_bound_report(workbook_path)
    workbook = openpyxl.load_workbook(workbook_path, data_only=False)
    data_only = openpyxl.load_workbook(workbook_path, data_only=True)
    try:
        assert tuple(workbook.sheetnames) == tuple(SHEET_NAMES)
        assert tuple(data_only.sheetnames) == tuple(SHEET_NAMES)
        assert _formula_coordinates(workbook) == []
        assert len(workbook[SHEET_ANALYSIS]._charts) == 1
        assert len(workbook[SHEET_ANALYSIS]._charts[0].series) == 4
    finally:
        workbook.close()
        data_only.close()


@pytest.mark.parametrize("n", (4, 5, 6))
def test_n4_to_n6_are_structural_offline_cases(tmp_path: Path, n: int) -> None:
    competitors = RIVALS[:n]
    result = _run(tmp_path, competitors)

    assert result.status is not ResultStatus.FAILED
    assert result.provisional_report_path == tmp_path / "report.xlsx"
    assert result.report_path is None
    assert all((tmp_path / name).is_file() for name in STAGE_FILES)
    assert _load(tmp_path / "raw.json")["competitor_count"] == n
    assert _load(tmp_path / "analysis.json")["competitor_count"] == n
    assert is_valid_bound_report(tmp_path / "report.xlsx")
    workbook = openpyxl.load_workbook(tmp_path / "report.xlsx", read_only=False)
    try:
        assert tuple(workbook.sheetnames) == tuple(SHEET_NAMES)
        assert len(workbook[SHEET_ANALYSIS]._charts) == 1
        assert len(workbook[SHEET_ANALYSIS]._charts[0].series) == n + 1
    finally:
        workbook.close()


def test_n7_manual_example_remains_reference_only(tmp_path: Path) -> None:
    manual_raw = _load(
        Path(__file__).parent / "fixtures" / "manual_example" / "raw.json"
    )
    competitors = tuple(manual_raw["competitors"])
    assert len(competitors) == 7
    source = ComposedFixtureSource(FixtureSource.from_manual_example())

    result = run_pipeline(
        manual_raw["client"]["domain"],
        competitors,
        {
            "geo": "tier1",
            "vertical": "high_competition",
            "currency": "USD",
            "monotonicity": True,
            "country_code": "US",
            "backlink_sample_limit": 100,
            "top_pages_limit": 25,
            "organic_keywords_limit": 25,
            "tariff_targets": {
                "starter": "500", "standard": "550", "growth": "600", "scale": "638.5",
            },
            "achievable_mode": "if",
        },
        outdir=tmp_path,
        source=source,
        reference_mode=True,
        delivery_level="offline_handoff",
    )

    assert result.status is not ResultStatus.FAILED
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in result.codes()
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert (tmp_path / "forecast.json").is_file()
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    assert not (tmp_path / REPORT_BINDING_NAME).exists()
    manifest = _load(tmp_path / "run-manifest.json")
    assert manifest["run_mode"] == "reference_only"
    assert manifest["client_output_eligible"] is False
    assert manifest["client_schema_compatible"] is False
