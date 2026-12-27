# -*- coding: utf-8 -*-
"""Targeted source-alignment tests for SA-03 launch inputs and geography plumbing."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Sequence

import pytest
from jsonschema import Draft202012Validator

import linkscope.pipeline.runner as pipeline_runner
from linkscope.collect.inputs import CollectError, build_settings
from linkscope.pipeline.__main__ import main
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.stages import PipelineError
from linkscope.modules.collect import collect
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.base import (
    ClassificationBacklink,
    OrganicCompetitor,
    OrganicKeyword,
    TopPage,
)
from linkscope.sources.fixture import FixtureSource


class RecordingOrganicSource(FixtureSource):
    """Fixture source that records parameters sent to organic methods."""

    def __init__(self) -> None:
        super().__init__()
        self.recorded_organic_keywords_country: list[str | None] = []
        self.recorded_organic_keywords_limit: list[int | None] = []
        self.recorded_organic_competitors_country: list[str | None] = []
        self.recorded_top_pages_limit: list[int | None] = []
        self.recorded_backlinks_limit: list[int | None] = []

    def organic_keywords(
        self,
        domain: str,
        *,
        country: str | None = "us",
        on: date | None = None,
        limit: int = 250,
    ) -> Sequence[OrganicKeyword]:
        self.recorded_organic_keywords_country.append(country)
        self.recorded_organic_keywords_limit.append(limit)
        return (
            OrganicKeyword(
                keyword="тест",
                best_position=5,
                best_position_url=f"https://{domain}/page",
                volume=100,
                sum_traffic=50.0,
            ),
        )

    def organic_competitors(
        self,
        domain: str,
        *,
        country: str | None = "us",
        on: date | None = None,
        limit: int = 20,
    ) -> Sequence[OrganicCompetitor]:
        self.recorded_organic_competitors_country.append(country)
        return (
            OrganicCompetitor(
                domain="comp1.example",
                keywords_common=10,
                domain_rating=30.0,
                traffic=100.0,
            ),
            OrganicCompetitor(
                domain="comp2.example",
                keywords_common=8,
                domain_rating=25.0,
                traffic=80.0,
            ),
            OrganicCompetitor(
                domain="comp3.example",
                keywords_common=6,
                domain_rating=20.0,
                traffic=60.0,
            ),
        )

    def top_pages(
        self,
        domain: str,
        *,
        on: date | None = None,
        limit: int = 100,
    ) -> Sequence[TopPage]:
        self.recorded_top_pages_limit.append(limit)
        return super().top_pages(domain, on=on, limit=limit)

    def classification_backlinks(
        self,
        domain: str,
        *,
        fields: Sequence[str] | None = None,
        limit: int = 250,
    ) -> Sequence[ClassificationBacklink]:
        self.recorded_backlinks_limit.append(limit)
        return super().classification_backlinks(domain, fields=fields, limit=limit)


def test_mandatory_falsifier_1_ru_country_propagation(tmp_path: Path) -> None:
    """Falsifier 1: country_code=RU, language_code=ru, region reaches fake organic source as country=ru."""
    source = RecordingOrganicSource()
    res = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="emerging",
        vertical="standard",
        country_code="RU",
        language_code="ru",
        region="Moscow",
    )
    assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    assert "ru" in source.recorded_organic_keywords_country

    raw_json = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw_json["settings"]["geography"]["country_code"] == "RU"
    assert raw_json["settings"]["geography"]["language_code"] == "ru"
    assert raw_json["settings"]["geography"]["region"] == "Moscow"

    manifest_json = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    collect_settings = manifest_json["input"]["settings"]["collect"]
    assert collect_settings["geography"]["country_code"] == "RU"
    assert collect_settings["geography"]["language_code"] == "ru"
    assert collect_settings["geography"]["region"] == "Moscow"
    assert collect_settings["country_code"] == "RU"


def test_direct_collect_rejects_non_text_region() -> None:
    with pytest.raises(CollectError, match="region must be text or null"):
        build_settings(
            {
                "price_geo": "tier1",
                "vertical": "standard",
                "currency": "USD",
                "monotonicity": True,
                "region": 123,
            }
        )


@pytest.mark.parametrize("position", [1, 2, 3])
def test_protected_only_queries_withhold_articles_after_geography_and_depth_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, position: int,
) -> None:
    """Protected ranks cannot provide an article anchor; collect inputs still propagate.

    Re-baselined 2026-10-16 (owner decision, mission
    NO-QUERY-ARTICLE-ALLOCATION): this run used to FAIL in
    the plan with "articles require an eligible own-page measured ranking
    query". Tariffs now see the same plan-page predicate, withhold articles,
    and the run completes without any article unit. The build_plan-level
    refusal itself is unchanged and still covered by the plan tests.
    """
    class ProtectedOrganicSource(RecordingOrganicSource):
        def organic_keywords(
            self, domain: str, *, country: str | None = "us",
            on: date | None = None, limit: int = 250,
        ) -> Sequence[OrganicKeyword]:
            return tuple(replace(hit, best_position=position)
                         for hit in super().organic_keywords(domain, country=country, on=on, limit=limit))

    observed_tariffs = []
    real_run_plan = pipeline_runner.run_plan

    def record_plan_tariffs(*args, **kwargs):
        observed_tariffs.append(kwargs["tariffs"])
        return real_run_plan(*args, **kwargs)

    monkeypatch.setattr(pipeline_runner, "run_plan", record_plan_tariffs)
    source = ProtectedOrganicSource()
    res = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="emerging",
        vertical="standard",
        country_code="RU",
        language_code="ru",
        region="Moscow",
        backlink_sample_limit=50,
        top_pages_limit=15,
        organic_keywords_limit=20,
    )
    assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, res.error
    assert len(observed_tariffs) == 1
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    assert tariffs == observed_tariffs[0]
    assert all(block["quantities"]["articles"] == 0 for block in tariffs["tariffs"].values())
    assert [(item["type"], item["reason"]) for item in tariffs["purchase_adjustments"]] == [
        ("articles", "no_eligible_measured_query")
    ]
    assert "articles" not in tariffs["type_proportions"]
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    for tariff_id, block in tariffs["tariffs"].items():
        rows = plan["first_month"][tariff_id]["rows"]
        assert not any(row["link_type"] == "articles" for row in rows)
        assert sum(row["quantity"] for row in rows) == sum(block["quantities"].values())
    assert "Статьи в закупку не включены" in plan["strategy"]["final_comment"]
    assert "ru" in source.recorded_organic_keywords_country
    assert source.recorded_backlinks_limit == [50] * 4
    assert source.recorded_top_pages_limit == [15] * 4
    assert source.recorded_organic_keywords_limit == [20]

    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    manifest = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    for settings in (raw["settings"], manifest["input"]["settings"]["collect"]):
        assert settings["geography"]["country_code"] == "RU"
        assert settings["geography"]["language_code"] == "ru"
        assert settings["geography"]["region"] == "Moscow"
        assert settings["backlink_sample_limit"] == 50
        assert settings["top_pages_limit"] == 15
        assert settings["organic_keywords_limit"] == 20


def test_mandatory_falsifier_2_missing_country_fails_before_paid_calls(tmp_path: Path) -> None:
    """Falsifier 2: Missing country on named source or auto-selection fails before calls with 0 paid calls."""
    # Named live source without country
    live_source = RecordingOrganicSource()
    live_source.is_live = True
    res_named = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path / "named",
        source=live_source,
        geo="tier1",
        vertical="standard",
    )
    assert res_named.status is ResultStatus.FAILED
    assert "country" in str(res_named.error).lower()

    # Auto selection without country
    res_auto = run_pipeline(
        "client.example",
        None,
        outdir=tmp_path / "auto",
        source="fixture",
        geo="tier1",
        vertical="standard",
    )
    assert res_auto.status is ResultStatus.FAILED
    assert "country" in str(res_auto.error).lower()

    # Offline fixture run with explicit competitors and missing country succeeds (offline compatible)
    res_offline = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path / "offline",
        source="fixture",
        geo="tier1",
        vertical="standard",
    )
    assert res_offline.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}


def test_mandatory_falsifier_3_priority_pages_anchors_exclusions_roundtrip(tmp_path: Path) -> None:
    """Falsifier 3: Priority pages, anchor wishes and exclusions survive pipeline."""
    source = RecordingOrganicSource()
    res = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="emerging",
        vertical="standard",
        country_code="RU",
        priority_pages=["https://client.example/target1", "https://client.example/target2"],
        anchor_wishes=["купить ссылки", "seo продвижение"],
        excluded_link_types=["crowd", "submits"],
    )
    assert res.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    raw_json = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw_json["settings"]["priority_pages"] == [
        "https://client.example/target1",
        "https://client.example/target2",
    ]
    assert raw_json["settings"]["anchor_wishes"] == ["купить ссылки", "seo продвижение"]
    assert raw_json["settings"]["excluded_link_types"] == ["crowd", "submits"]

    manifest_json = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    assert manifest_json["input"]["settings"]["collect"]["priority_pages"] == [
        "https://client.example/target1",
        "https://client.example/target2",
    ]
    assert manifest_json["input"]["settings"]["collect"]["anchor_wishes"] == [
        "купить ссылки",
        "seo продвижение",
    ]
    assert manifest_json["input"]["settings"]["collect"]["excluded_link_types"] == [
        "crowd",
        "submits",
    ]


def test_mandatory_falsifier_4_explicit_depth_limits_and_resume_invalidation(tmp_path: Path) -> None:
    """Falsifier 4: Explicit limits reach source calls; changing a limit invalidates resume."""
    source = RecordingOrganicSource()
    res1 = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="emerging",
        vertical="standard",
        country_code="RU",
        backlink_sample_limit=50,
        top_pages_limit=15,
        organic_keywords_limit=20,
    )
    assert res1.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    assert 50 in source.recorded_backlinks_limit
    assert 15 in source.recorded_top_pages_limit
    assert 20 in source.recorded_organic_keywords_limit

    # Incompatible resume: change backlink_sample_limit from 50 to 100 without force
    source2 = RecordingOrganicSource()
    res2 = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source2,
        geo="emerging",
        vertical="standard",
        country_code="RU",
        backlink_sample_limit=100,
        top_pages_limit=15,
        organic_keywords_limit=20,
    )
    assert res2.status is ResultStatus.FAILED
    assert "manifest mismatch" in str(res2.error).lower()


def test_default_mvp_depth_profile_reaches_source_raw_manifest_and_resume(
    tmp_path: Path,
) -> None:
    source = RecordingOrganicSource()
    first = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="emerging",
        vertical="standard",
        country_code="RU",
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED
    assert source.recorded_backlinks_limit == [100] * 4
    assert source.recorded_top_pages_limit == [25] * 4
    assert source.recorded_organic_keywords_limit == [25]

    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    manifest = json.loads(
        (tmp_path / "run-manifest.json").read_text(encoding="utf-8")
    )
    expected = {
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
    }
    assert {name: raw["settings"][name] for name in expected} == expected
    collect_settings = manifest["input"]["settings"]["collect"]
    assert {name: collect_settings[name] for name in expected} == expected

    changed = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=RecordingOrganicSource(),
        geo="emerging",
        vertical="standard",
        country_code="RU",
        backlink_sample_limit=50,
        stop_after="collect",
    )
    assert changed.status is ResultStatus.FAILED
    assert "manifest mismatch" in str(changed.error).lower()


def test_mandatory_falsifier_5_omitted_depth_demo_vs_nondemo(tmp_path: Path) -> None:
    """Falsifier 5: Omitted depth in demo does not assert approved values; non-demo remains withheld."""
    # Demo run
    res_demo = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path / "demo",
        source="fixture",
        geo="tier1",
        vertical="standard",
        delivery_level="demo",
    )
    assert res_demo.delivery_level == "demo"
    assert res_demo.provisional_report_path is not None

    # Offline handoff run
    res_handoff = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path / "handoff",
        source="fixture",
        geo="tier1",
        vertical="standard",
        delivery_level="offline_handoff",
    )
    # Under SA-01, offline_handoff with fixture is withheld
    assert res_handoff.report_path is None
    assert len(res_handoff.withheld_reasons) > 0


def test_cli_parser_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI parser accepts all 9 new arguments and executes successfully."""
    argv = [
        "--domain", "client.example",
        "--competitors", "c1.example,c2.example,c3.example",
        "--outdir", str(tmp_path),
        "--source", "fixture",
        "--geo", "emerging",
        "--vertical", "standard",
        "--country-code", "RU",
        "--region", "Moscow",
        "--language-code", "ru",
        "--priority-pages", "https://client.example/p1,https://client.example/p2",
        "--anchor-wishes", "wish1,wish2",
        "--excluded-link-types", "crowd,submits",
        "--backlink-sample-limit", "80",
        "--top-pages-limit", "20",
        "--organic-keywords-limit", "20",
    ]
    exit_code = main(argv)
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] in {"SUCCESS", "SUCCESS_WITH_WARNINGS"}

    raw_json = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw_json["settings"]["geography"]["country_code"] == "RU"
    assert raw_json["settings"]["geography"]["region"] == "Moscow"
    assert raw_json["settings"]["geography"]["language_code"] == "ru"
    assert raw_json["settings"]["priority_pages"] == ["https://client.example/p1", "https://client.example/p2"]
    assert raw_json["settings"]["anchor_wishes"] == ["wish1", "wish2"]
    assert raw_json["settings"]["excluded_link_types"] == ["crowd", "submits"]
    assert raw_json["settings"]["backlink_sample_limit"] == 80
    assert raw_json["settings"]["top_pages_limit"] == 20
    assert raw_json["settings"]["organic_keywords_limit"] == 20


def test_cli_omitted_depths_record_mvp_defaults(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(
        [
            "--domain", "client.example",
            "--competitors", "c1.example,c2.example,c3.example",
            "--outdir", str(tmp_path),
            "--source", "fixture",
            "--geo", "emerging",
            "--vertical", "standard",
            "--country-code", "RU",
            "--stop-after", "collect",
        ]
    )
    assert exit_code == 0
    capsys.readouterr()
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["settings"]["backlink_sample_limit"] == 100
    assert raw["settings"]["top_pages_limit"] == 25
    assert raw["settings"]["organic_keywords_limit"] == 25


def test_missing_country_precedes_named_live_source_construction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def must_not_resolve(_source: object) -> object:
        raise AssertionError("source constructed before the country gate")

    monkeypatch.setattr(pipeline_runner, "resolve_source", must_not_resolve)
    result = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source="ahrefs",
        geo="tier1",
        vertical="standard",
    )
    assert result.status is ResultStatus.FAILED
    assert "country" in str(result.error).lower()


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("backlink_sample_limit", 0),
        ("top_pages_limit", -1),
        ("organic_keywords_limit", 1.5),
        ("backlink_sample_limit", "not-an-integer"),
    ),
)
def test_explicit_invalid_depth_fails_instead_of_restoring_a_default(
    name: str,
    value: object,
) -> None:
    with pytest.raises(PipelineError, match="positive integer"):
        parse_pipeline_settings(
            {"geo": "tier1", "vertical": "standard", name: value}
        )


@pytest.mark.parametrize("country", ("R", "USA", "РУ", " "))
def test_invalid_country_is_not_truncated_or_silently_omitted(country: str) -> None:
    with pytest.raises(PipelineError, match="country_code"):
        parse_pipeline_settings(
            {"geo": "tier1", "vertical": "standard", "country_code": country}
        )


def test_resume_mismatch_precedes_source_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = RecordingOrganicSource()
    first = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="tier1",
        vertical="standard",
        country_code="US",
        backlink_sample_limit=50,
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED

    def must_not_resolve(_source: object) -> object:
        raise AssertionError("source constructed before resume validation")

    monkeypatch.setattr(pipeline_runner, "resolve_source", must_not_resolve)
    second = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="tier1",
        vertical="standard",
        country_code="US",
        backlink_sample_limit=51,
        stop_after="collect",
    )
    assert second.status is ResultStatus.FAILED
    assert "manifest mismatch" in str(second.error).lower()


def test_explicit_depth_fields_are_declared_by_raw_schema(tmp_path: Path) -> None:
    result = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source="fixture",
        geo="tier1",
        vertical="standard",
        country_code="US",
        backlink_sample_limit=50,
        top_pages_limit=15,
        organic_keywords_limit=20,
        stop_after="collect",
    )
    assert result.status is not ResultStatus.FAILED
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    schema_path = Path(__file__).resolve().parents[1] / "design/schemas/raw.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(raw)


def test_live_omitted_depth_uses_authorized_defaults_before_source_resolution(
    tmp_path: Path,
) -> None:
    source = RecordingOrganicSource()
    source.is_live = True
    result = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=source,
        geo="tier1",
        vertical="standard",
        country_code="US",
        stop_after="collect",
    )
    assert result.status is not ResultStatus.FAILED
    assert source.recorded_backlinks_limit == [100] * 4
    assert source.recorded_top_pages_limit == [25] * 4
    assert source.recorded_organic_keywords_limit == [25]


def test_collect_facade_auto_selection_without_country_makes_no_source_call() -> None:
    source = RecordingOrganicSource()
    source.is_live = True
    result = collect(
        "client.example",
        None,
        {
            "geography": {"price_geo": "tier1"},
            "currency": "USD",
            "vertical": "standard",
            "horizon_months": 12,
            "monotonicity": True,
            "backlink_sample_limit": 50,
            "top_pages_limit": 15,
            "organic_keywords_limit": 20,
        },
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert "country" in str(result.error).lower()
    assert source.recorded_organic_competitors_country == []
    assert source.recorded_backlinks_limit == []


@pytest.mark.parametrize(
    ("name", "value", "cap"),
    (
        ("backlink_sample_limit", 101, 100),
        ("top_pages_limit", 26, 25),
        ("organic_keywords_limit", 26, 25),
    ),
)
def test_over_cap_depth_rejected_by_parser(
    name: str,
    value: int,
    cap: int,
) -> None:
    with pytest.raises(PipelineError, match=str(cap)):
        parse_pipeline_settings(
            {"geo": "tier1", "vertical": "standard", name: value}
        )


@pytest.mark.parametrize(
    ("name", "value", "cap"),
    (
        ("backlink_sample_limit", 101, 100),
        ("top_pages_limit", 26, 25),
        ("organic_keywords_limit", 26, 25),
    ),
)
def test_over_cap_depth_rejected_by_collect_mapping(
    name: str,
    value: int,
    cap: int,
) -> None:
    with pytest.raises(PipelineError, match=str(cap)):
        PipelineSettings(geo="tier1", vertical="standard", **{name: value}).collect_mapping()


@pytest.mark.parametrize(
    ("name", "cap"),
    (
        ("backlink_sample_limit", 100),
        ("top_pages_limit", 25),
        ("organic_keywords_limit", 25),
    ),
)
def test_collect_mapping_normalises_numeric_string_at_cap(
    name: str,
    cap: int,
) -> None:
    mapping = PipelineSettings(
        geo="tier1", vertical="standard", **{name: str(cap)}
    ).collect_mapping()
    assert mapping[name] == cap


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("backlink_sample_limit", 100.9),
        ("top_pages_limit", 25.9),
        ("organic_keywords_limit", 25.9),
    ),
)
def test_collect_mapping_rejects_fractional_depth(
    name: str,
    value: float,
) -> None:
    with pytest.raises(PipelineError, match="positive integer"):
        PipelineSettings(
            geo="tier1", vertical="standard", **{name: value}
        ).collect_mapping()


@pytest.mark.parametrize(
    ("name", "value", "cap"),
    (
        ("backlink_sample_limit", 101, 100),
        ("top_pages_limit", 26, 25),
        ("organic_keywords_limit", 26, 25),
    ),
)
def test_over_cap_depth_precedes_source_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: int,
    cap: int,
) -> None:
    def must_not_resolve(_source: object) -> object:
        raise AssertionError("source constructed before depth cap gate")

    monkeypatch.setattr(pipeline_runner, "resolve_source", must_not_resolve)
    result = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source="ahrefs",
        geo="tier1",
        vertical="standard",
        country_code="US",
        **{name: value},
    )
    assert result.status is ResultStatus.FAILED
    assert str(cap) in str(result.error)


@pytest.mark.parametrize(
    ("name", "value", "cap"),
    (
        ("backlink_sample_limit", 101, 100),
        ("top_pages_limit", 26, 25),
        ("organic_keywords_limit", 26, 25),
    ),
)
def test_collect_rejects_over_cap_depth_before_source_calls(
    name: str,
    value: int,
    cap: int,
) -> None:
    source = RecordingOrganicSource()
    settings = {
        "geography": {"price_geo": "tier1", "country_code": "US"},
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
        "backlink_sample_limit": 50,
        "top_pages_limit": 15,
        "organic_keywords_limit": 20,
        name: value,
    }
    result = collect(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        settings,
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert str(cap) in str(result.error)
    assert source.recorded_organic_competitors_country == []
    assert source.recorded_backlinks_limit == []
    assert source.recorded_top_pages_limit == []
    assert source.recorded_organic_keywords_limit == []


def test_raw_schema_declares_mvp_depth_maxima() -> None:
    schema_path = Path(__file__).resolve().parents[1] / "design/schemas/raw.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    props = schema["$defs"]["settings"]["properties"]
    assert props["backlink_sample_limit"]["maximum"] == 100
    assert props["top_pages_limit"]["maximum"] == 25
    assert props["organic_keywords_limit"]["maximum"] == 25
