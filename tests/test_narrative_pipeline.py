# -*- coding: utf-8 -*-
"""Parent-owned pipeline wiring for optional narrative and rebuild-saved."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from linkscope.modules.report import build_workbook, build_workbook_with_diagnostics
from linkscope.pipeline.report_binding import UPSTREAM_JSON_NAMES, _canonical_marker_shape
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.status import DiagnosticCode
from tests.test_report import make_contracts


def test_narrative_settings_stay_off_the_collect_contract() -> None:
    parsed = parse_pipeline_settings({"geo": "tier1", "vertical": "standard"})
    mapping = parsed.collect_mapping()
    assert parsed.narrative_mode == "off"
    assert "narrative_mode" not in mapping
    assert "rebuild_saved" not in mapping


def test_run_pipeline_additive_kwargs_default_off() -> None:
    signature = inspect.signature(run_pipeline)
    assert signature.parameters["narrative_mode"].default is None
    assert signature.parameters["rebuild_saved"].default is False
    assert "_deadline" not in signature.parameters


def test_upstream_binding_still_has_exactly_six_json_names() -> None:
    assert UPSTREAM_JSON_NAMES == (
        "raw.json",
        "classified.json",
        "analysis.json",
        "tariffs.json",
        "forecast.json",
        "plan.json",
    )
    historical = {
        "binding_version": "1.0.0",
        "report": {"name": "report.xlsx", "sha256": "a" * 64},
        "upstream_sha256": {name: "b" * 64 for name in UPSTREAM_JSON_NAMES},
        "manifest": {"fingerprint": "c" * 64, "created_by_run_id": "run-1"},
    }
    assert _canonical_marker_shape(historical)
    extra = dict(historical)
    extra["seventh"] = "no"
    assert not _canonical_marker_shape(extra)
    narrative = dict(historical)
    narrative["narrative"] = {
        "schema_version": "1.0.0",
        "prompt_version": "1.0.0",
        "evidence_sha256": "d" * 64,
        "narrative_sha256": "e" * 64,
        "provider": "fake",
        "model": "fake-v1",
    }
    assert _canonical_marker_shape(narrative)


def test_deterministic_workbook_without_narrative_blocks(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    path = tmp_path / "report.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    import openpyxl

    wb = openpyxl.load_workbook(path)
    assert "Выводы и рекомендации" in wb.sheetnames
    ws = wb["Выводы и рекомендации"]
    titles = [ws[f"A{row}"].value for row in range(3, 12) if ws[f"A{row}"].value]
    assert "Резюме анализа" in titles
    assert "Рекомендации" not in titles


def test_cli_defaults_keep_narrative_off() -> None:
    from linkscope.pipeline.__main__ import build_parser

    default = build_parser().parse_args(
        [
            "--domain",
            "client.example",
            "--outdir",
            "/tmp/unused",
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
        ]
    )
    assert default.narrative_mode == "off"
    assert default.rebuild_saved is False
    args = build_parser().parse_args(
        [
            "--domain",
            "client.example",
            "--outdir",
            "/tmp/unused",
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
            "--narrative",
            "fake",
            "--rebuild-saved",
        ]
    )
    assert args.narrative_mode == "fake"
    assert args.rebuild_saved is True


def test_narrative_review_codes_exist() -> None:
    assert DiagnosticCode.NARRATIVE_UNAVAILABLE.value == "NARRATIVE_UNAVAILABLE"
    assert DiagnosticCode.NARRATIVE_VALIDATION_FAILED.value == "NARRATIVE_VALIDATION_FAILED"
    assert DiagnosticCode.NARRATIVE_STALE.value == "NARRATIVE_STALE"


def test_rebuild_saved_does_not_construct_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = run_pipeline(
        "client.example",
        ("a.example", "b.example", "c.example"),
        PipelineSettings(geo="tier1", vertical="standard"),
        outdir=tmp_path,
        source="fixture",
        stop_after="collect",
    )
    assert seeded.error is None
    assert (tmp_path / "raw.json").is_file()

    def boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("resolve_source must not run for rebuild-saved")

    monkeypatch.setattr("linkscope.pipeline.runner.resolve_source", boom)
    rebuilt = run_pipeline(
        "client.example",
        ("a.example", "b.example", "c.example"),
        PipelineSettings(geo="tier1", vertical="standard"),
        outdir=tmp_path,
        source="ahrefs",
        rebuild_saved=True,
    )
    assert "collect" not in rebuilt.ran
    assert rebuilt.status is not None


def test_pipeline_fake_narrative_publishes_sidecar_and_binding(tmp_path: Path) -> None:
    settings = parse_pipeline_settings(
        {
            "geo": "tier1",
            "vertical": "standard",
            "currency": "USD",
            "horizon": 12,
            "country_code": "US",
            "backlink_sample_limit": 100,
            "top_pages_limit": 25,
            "organic_keywords_limit": 25,
            "tariff_targets": {
                "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
            },
        }
    )
    result = run_pipeline(
        "client.example",
        ("rival-a.example", "rival-b.example", "rival-c.example"),
        settings,
        outdir=tmp_path,
        source="fixture",
        narrative_mode="fake",
    )
    assert result.status is not None
    assert (tmp_path / "narrative.json").is_file()
    assert (tmp_path / "report.xlsx").is_file()
    marker = json.loads((tmp_path / "report-binding.json").read_text(encoding="utf-8"))
    assert "narrative" in marker
    assert set(marker["upstream_sha256"]) == set(UPSTREAM_JSON_NAMES)
    document = json.loads((tmp_path / "narrative.json").read_text(encoding="utf-8"))
    assert "recommendations" in document["blocks"]
    import openpyxl

    wb = openpyxl.load_workbook(tmp_path / "report.xlsx")
    ws = wb["Выводы и рекомендации"]
    titles = [ws[f"A{row}"].value for row in range(1, 16)]
    assert "Рекомендации" in titles


def test_workbook_narrative_blocks_keyword_renders_recommendations(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    path = tmp_path / "report.xlsx"
    blocks = {
        "resume": "Для client.com: доменов-доноров - 50.",
        "budget": 'Рассчитанные месячные бюджеты: "Scale" - 2000 $.',
        "gap": "Расчётная разница: 20 доменов-доноров.",
        "risk": "Фактический результат может отличаться.",
        "recommendations": "Сначала закройте разрыв по донорам на выбранных страницах.",
    }
    build_workbook_with_diagnostics(
        analysis,
        tariffs,
        forecast,
        plan,
        path,
        diagnostics=(),
        narrative_blocks=blocks,
    )
    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb["Выводы и рекомендации"]
    values = [ws[f"B{row}"].value for row in range(1, 16)]
    assert any(
        isinstance(item, str) and "Сначала закройте разрыв" in item for item in values
    )
    assert any(ws[f"A{row}"].value == "Рекомендации" for row in range(1, 16))
