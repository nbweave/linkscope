"""Tests for configurable 1..8 tier profiles across tariffs, forecast, plan, reporting, and pipeline."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
from jsonschema import Draft202012Validator, FormatChecker

from linkscope.modules.forecast import run_forecast
from linkscope.modules.plan import build_plan
from linkscope.modules.tariffs import (
    DEFAULT_PROFILE,
    PRESET_PROFILES,
    TierProfileError,
    compute_tariffs,
    load_tier_profile,
    profile_sha256,
    tier_metadata,
)
from linkscope.narrative.evidence import build_evidence_packet
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.__main__ import main as cli_main
from linkscope.reporting.client_export import export_client_workbook
from linkscope.reporting.contracts import SHEET_FORECAST_LINKS, SHEET_OFFER, SHEET_PLAN
from linkscope.reporting.workbook import build_workbook
from linkscope.tariffs.submit_cap import build_capped_option, resolve_type_caps

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = REPO_ROOT / "design" / "schemas"
PROFILES_DIR = REPO_ROOT / "examples" / "profiles"


def _validator(name: str) -> Draft202012Validator:
    schema = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _sample_analysis() -> dict:
    return {
        "schema_version": "1.0.0",
        "run_id": "tier-profile-test",
        "produced_at": "2026-10-10T00:00:00Z",
        "competitor_count": 3,
        "client": {
            "domain": "client.example",
            "metrics": {
                "backlinks": {"value": 400, "available": True},
                "referring_domains": {"value": 60, "available": True},
                "referring_domains_non_spam": {"value": 50, "available": True, "basis": "exact_population"},
                "url_rating": {"value": 18, "available": True},
                "domain_rating": {"value": 24, "available": True},
                "url_traffic": {"value": 1200, "available": True},
                "keywords": {"value": 300, "available": True},
                "links_growth_year": {"value": 120, "available": True},
                "referring_domains_growth_year": {"value": 24, "available": True},
                "referring_domains_non_spam_growth_year": {"value": 18, "available": True},
            },
            "age_years": {"value": 3.0, "available": True},
            "indexed_pages": {"value": 120, "available": True},
        },
        "competitors": [
            {
                "domain": "comp-a.example",
                "anomalous": False,
                "metrics": {
                    "backlinks": {"value": 2400, "available": True},
                    "referring_domains": {"value": 260, "available": True},
                    "referring_domains_non_spam": {"value": 210, "available": True, "basis": "exact_population"},
                    "url_rating": {"value": 35, "available": True},
                    "domain_rating": {"value": 46, "available": True},
                    "url_traffic": {"value": 9500, "available": True},
                    "keywords": {"value": 1800, "available": True},
                    "links_growth_year": {"value": 900, "available": True},
                    "referring_domains_growth_year": {"value": 120, "available": True},
                    "referring_domains_non_spam_growth_year": {"value": 96, "available": True},
                },
                "age_years": {"value": 6.0, "available": True},
                "indexed_pages": {"value": 200, "available": True},
            },
            {
                "domain": "comp-b.example",
                "anomalous": False,
                "metrics": {
                    "backlinks": {"value": 3200, "available": True},
                    "referring_domains": {"value": 340, "available": True},
                    "referring_domains_non_spam": {"value": 280, "available": True, "basis": "exact_population"},
                    "url_rating": {"value": 40, "available": True},
                    "domain_rating": {"value": 52, "available": True},
                    "url_traffic": {"value": 12000, "available": True},
                    "keywords": {"value": 2400, "available": True},
                    "links_growth_year": {"value": 1100, "available": True},
                    "referring_domains_growth_year": {"value": 144, "available": True},
                    "referring_domains_non_spam_growth_year": {"value": 120, "available": True},
                },
                "age_years": {"value": 7.0, "available": True},
                "indexed_pages": {"value": 240, "available": True},
            },
            {
                "domain": "comp-c.example",
                "anomalous": False,
                "metrics": {
                    "backlinks": {"value": 1800, "available": True},
                    "referring_domains": {"value": 220, "available": True},
                    "referring_domains_non_spam": {"value": 190, "available": True, "basis": "exact_population"},
                    "url_rating": {"value": 30, "available": True},
                    "domain_rating": {"value": 42, "available": True},
                    "url_traffic": {"value": 8000, "available": True},
                    "keywords": {"value": 1500, "available": True},
                    "links_growth_year": {"value": 600, "available": True},
                    "referring_domains_growth_year": {"value": 96, "available": True},
                    "referring_domains_non_spam_growth_year": {"value": 84, "available": True},
                },
                "age_years": {"value": 5.0, "available": True},
                "indexed_pages": {"value": 180, "available": True},
            },
        ],
        "averages": {
            "referring_domains": {"value": 273.33, "available": True},
            "referring_domains_non_spam": {"value": 226.67, "available": True, "basis": "exact_population"},
            "url_traffic": {"value": 9833.33, "available": True},
        },
        "gaps": {
            "referring_domains": {"value": 213.33, "available": True},
            "url_traffic": {"value": 8633.33, "available": True},
        },
        "dr_distribution": {
            "client": {
                "domain": "client.example",
                "buckets": [
                    {"dr_min": 0, "dr_max": 19, "count": 20, "share": 0.4},
                    {"dr_min": 20, "dr_max": 39, "count": 20, "share": 0.4},
                    {"dr_min": 40, "dr_max": 59, "count": 10, "share": 0.2},
                ],
            },
            "competitors": [
                {
                    "domain": "comp-a.example",
                    "buckets": [
                        {"dr_min": 0, "dr_max": 19, "count": 25, "share": 0.25},
                        {"dr_min": 20, "dr_max": 39, "count": 45, "share": 0.45},
                        {"dr_min": 40, "dr_max": 59, "count": 30, "share": 0.30},
                    ],
                },
                {
                    "domain": "comp-b.example",
                    "buckets": [
                        {"dr_min": 0, "dr_max": 19, "count": 20, "share": 0.20},
                        {"dr_min": 20, "dr_max": 39, "count": 50, "share": 0.50},
                        {"dr_min": 40, "dr_max": 59, "count": 30, "share": 0.30},
                    ],
                },
                {
                    "domain": "comp-c.example",
                    "buckets": [
                        {"dr_min": 0, "dr_max": 19, "count": 30, "share": 0.30},
                        {"dr_min": 20, "dr_max": 39, "count": 40, "share": 0.40},
                        {"dr_min": 40, "dr_max": 59, "count": 30, "share": 0.30},
                    ],
                },
            ],
        },
        "type_shares": {
            "with_spam": {
                "competitors": [
                    {"domain": "comp-a.example", "categories": {"crowd": {"count": 20, "share": 0.2}, "articles": {"count": 30, "share": 0.3}, "submits": {"count": 40, "share": 0.4}, "regional_directory": {"count": 10, "share": 0.1}, "pbn": {"count": 0, "share": 0.0}, "web3": {"count": 0, "share": 0.0}, "other": {"count": 0, "share": 0.0}}},
                    {"domain": "comp-b.example", "categories": {"crowd": {"count": 20, "share": 0.2}, "articles": {"count": 30, "share": 0.3}, "submits": {"count": 40, "share": 0.4}, "regional_directory": {"count": 10, "share": 0.1}, "pbn": {"count": 0, "share": 0.0}, "web3": {"count": 0, "share": 0.0}, "other": {"count": 0, "share": 0.0}}},
                    {"domain": "comp-c.example", "categories": {"crowd": {"count": 20, "share": 0.2}, "articles": {"count": 30, "share": 0.3}, "submits": {"count": 40, "share": 0.4}, "regional_directory": {"count": 10, "share": 0.1}, "pbn": {"count": 0, "share": 0.0}, "web3": {"count": 0, "share": 0.0}, "other": {"count": 0, "share": 0.0}}},
                ],
                "competitor_average": {
                    "crowd": {"share": 0.2},
                    "articles": {"share": 0.3},
                    "submits": {"share": 0.4},
                    "regional_directory": {"share": 0.1},
                    "pbn": {"share": 0.0},
                    "web3": {"share": 0.0},
                    "other": {"share": 0.0},
                },
            },
            "without_spam": {
                "competitors": [
                    {"domain": "comp-a.example", "categories": {"crowd": {"count": 20, "share": 0.2}, "articles": {"count": 30, "share": 0.3}, "submits": {"count": 40, "share": 0.4}, "regional_directory": {"count": 10, "share": 0.1}, "pbn": {"count": 0, "share": 0.0}, "web3": {"count": 0, "share": 0.0}, "other": {"count": 0, "share": 0.0}}},
                    {"domain": "comp-b.example", "categories": {"crowd": {"count": 20, "share": 0.2}, "articles": {"count": 30, "share": 0.3}, "submits": {"count": 40, "share": 0.4}, "regional_directory": {"count": 10, "share": 0.1}, "pbn": {"count": 0, "share": 0.0}, "web3": {"count": 0, "share": 0.0}, "other": {"count": 0, "share": 0.0}}},
                    {"domain": "comp-c.example", "categories": {"crowd": {"count": 20, "share": 0.2}, "articles": {"count": 30, "share": 0.3}, "submits": {"count": 40, "share": 0.4}, "regional_directory": {"count": 10, "share": 0.1}, "pbn": {"count": 0, "share": 0.0}, "web3": {"count": 0, "share": 0.0}, "other": {"count": 0, "share": 0.0}}},
                ],
                "competitor_average": {
                    "crowd": {"share": 0.2},
                    "articles": {"share": 0.3},
                    "submits": {"share": 0.4},
                    "regional_directory": {"share": 0.1},
                    "pbn": {"share": 0.0},
                    "web3": {"share": 0.0},
                    "other": {"share": 0.0},
                },
            },
        },
    }


def _sample_raw() -> dict:
    return {
        "run_id": "tier-profile-test",
        "client": {
            "domain": "client.example",
            "top_pages": [
                {"url": "https://client.example/", "ur": 18},
                {"url": "https://client.example/pricing", "ur": 12},
                {"url": "https://client.example/features", "ur": 10},
                {"url": "https://client.example/docs", "ur": 9},
                {"url": "https://client.example/guides/seo", "ur": 8},
            ],
            "organic_keywords": [
                {"keyword": "backlink analytics tool", "url": "https://client.example/features", "position": 8, "volume": 1200},
                {"keyword": "link building planner", "url": "https://client.example/pricing", "position": 11, "volume": 800},
                {"keyword": "seo link audit guide", "url": "https://client.example/guides/seo", "position": 14, "volume": 650},
                {"keyword": "backlink api docs", "url": "https://client.example/docs", "position": 9, "volume": 500},
            ],
        },
    }


def test_example_profiles_match_schema_and_load():
    validator = _validator("tier-profile.schema.json")
    for path in sorted(PROFILES_DIR.glob("*")):
        profile = load_tier_profile(path)
        assert 1 <= len(profile.tiers) <= 8
        assert len(profile_sha256(profile)) == 64
        if path.suffix == ".json":
            raw = json.loads(path.read_text(encoding="utf-8"))
            errors = list(validator.iter_errors(raw))
            assert not errors, f"{path.name}: {errors}"
        else:
            import tomllib
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
            errors = list(validator.iter_errors(raw))
            assert not errors, f"{path.name}: {errors}"


def test_presets_registered_and_valid():
    assert set(PRESET_PROFILES) == {"default", "saas_3tier", "compact_2tier"}
    assert load_tier_profile("default") is DEFAULT_PROFILE
    assert load_tier_profile("saas_3tier").tier_order == ("starter", "growth", "scale")
    assert load_tier_profile("compact_2tier").tier_order == ("baseline", "target")


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"id": "empty", "name": "Empty", "tiers": [], "pricing": {"currency": "USD", "min_budget": 100, "base_prices": {"crowd": 10}}},
        {
            "id": "too_many",
            "name": "Nine",
            "tiers": [{"id": f"t{i}", "label": f"T{i}"} for i in range(9)],
            "pricing": {"currency": "USD", "min_budget": 100, "base_prices": {"crowd": 10}},
        },
        {
            "id": "dup",
            "name": "Dup",
            "tiers": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}],
            "pricing": {"currency": "USD", "min_budget": 100, "base_prices": {"crowd": 10}},
        },
        {
            "id": "bad_ccy",
            "name": "Bad Currency",
            "tiers": [{"id": "solo", "label": "Solo"}],
            "pricing": {"currency": "usdollars", "min_budget": 100, "base_prices": {"crowd": 10}},
        },
        {
            "id": "neg_price",
            "name": "Negative Price",
            "tiers": [{"id": "solo", "label": "Solo"}],
            "pricing": {"currency": "USD", "min_budget": 100, "base_prices": {"crowd": -5}},
        },
        {
            "id": "two_anchors",
            "name": "Two Anchors",
            "tiers": [
                {"id": "a", "label": "A", "role": "anchor"},
                {"id": "b", "label": "B", "role": "anchor"},
            ],
            "pricing": {"currency": "USD", "min_budget": 100, "base_prices": {"crowd": 10}},
        },
    ],
)
def test_invalid_profiles_rejected(bad_payload):
    with pytest.raises(TierProfileError):
        load_tier_profile(bad_payload)


def _run_full_stack(profile_spec, *, geo: str, vertical: str, tmp_path: Path):
    analysis = _sample_analysis()
    raw = _sample_raw()
    profile = load_tier_profile(profile_spec)

    tariff_res = compute_tariffs(
        analysis,
        {"geo": geo, "vertical": vertical, "tier_profile": profile},
        run_id=f"run-{profile.id}",
    )
    tariffs_doc = tariff_res.document
    assert not list(_validator("tariffs.schema.json").iter_errors(tariffs_doc))
    assert tuple(tariffs_doc["tariffs"].keys()) == profile.tier_order
    assert tariffs_doc["tier_order"] == list(profile.tier_order)
    assert tariffs_doc["profile"]["id"] == profile.id

    forecast_res = run_forecast(analysis, tariffs_doc)
    assert forecast_res.document is not None
    forecast_doc = forecast_res.document
    assert not list(_validator("forecast.schema.json").iter_errors(forecast_doc))
    assert tuple(forecast_doc["by_tariff"].keys()) == profile.tier_order

    plan_doc = build_plan(raw, tariffs_doc, analysis)
    assert not list(_validator("plan.schema.json").iter_errors(plan_doc))
    assert tuple(plan_doc["first_month"].keys()) == profile.tier_order

    evidence = build_evidence_packet(
        analysis, tariffs_doc, forecast_doc, plan_doc, run_id=f"run-{profile.id}"
    )
    assert not list(_validator("narrative-evidence.schema.json").iter_errors(evidence))
    assert evidence["plan_identity"]["tariff_ids"] == list(profile.tier_order)

    canonical_xlsx = tmp_path / f"{profile.id}_report.xlsx"
    build_workbook(analysis, tariffs_doc, forecast_doc, plan_doc, canonical_xlsx)
    wb = openpyxl.load_workbook(canonical_xlsx)
    try:
        offer = wb[SHEET_OFFER]
        qty_col = next(c.column for c in offer[2] if c.value == "Ссылки")
        found_labels = [
            offer.cell(r, qty_col - 1).value
            for r in range(2, offer.max_row + 1)
            if offer.cell(r, qty_col).value == "Ссылки"
        ]
        assert found_labels == [profile.tier_labels[tid] for tid in profile.tier_order]

        plan_ws = wb[SHEET_PLAN]
        plan_headers = [r for r in range(1, plan_ws.max_row + 1) if plan_ws.cell(r, 1).value == "Тип ссылки"]
        assert len(plan_headers) == len(profile.tiers)

        fc_ws = wb[SHEET_FORECAST_LINKS]
        fc_headers = [r for r in range(1, fc_ws.max_row + 1) if fc_ws.cell(r, 1).value == "Месяц"]
        assert len(fc_headers) == len(profile.tiers)
    finally:
        wb.close()

    client_xlsx = tmp_path / f"{profile.id}_client.xlsx"
    export_client_workbook(canonical_xlsx, client_xlsx)
    cwb = openpyxl.load_workbook(client_xlsx)
    try:
        assert cwb.custom_doc_props["ReportFormat"].value == "client-six-sheet-v1"
        assert "SourceWorkbookSHA256" in {p.name for p in cwb.custom_doc_props.props}
        assert "CellProjectionMap" in {p.name for p in cwb.custom_doc_props.props}
        fc_out = cwb["Прогноз"]
        variants = [
            fc_out.cell(r, 1).value
            for r in range(4, 4 + (1 + len(profile.tiers)) * 4, 4)
        ]
        assert variants == ["Без закупки", *[profile.tier_labels[tid] for tid in profile.tier_order]]
    finally:
        cwb.close()

    return tariffs_doc, forecast_doc, plan_doc


def test_one_tier_gbp_profile_end_to_end(tmp_path):
    one_tier = {
        "id": "single_uk_gbp",
        "name": "Single UK Tier (GBP)",
        "tiers": [{"id": "recommended", "label": "Recommended", "role": "benchmark"}],
        "pricing": {
            "currency": "GBP",
            "currency_symbol": "£",
            "min_budget": 600,
            "unit_prices": {"crowd": 12, "submits": 3, "regional_directory": 20},
            "outreach_by_vertical": {"default": 180},
        },
        "type_caps": {},
    }
    tariffs_doc, _, _ = _run_full_stack(one_tier, geo="uk", vertical="saas", tmp_path=tmp_path)
    assert tariffs_doc["price_list"]["currency"] == "GBP"
    assert tariffs_doc["currency_symbol"] == "£"
    assert resolve_type_caps(tariffs_doc) == {}
    assert build_capped_option(tariffs_doc, "recommended") is None


def test_two_tier_preset_end_to_end(tmp_path):
    tariffs_doc, _, _ = _run_full_stack("compact_2tier", geo="tier1", vertical="standard", tmp_path=tmp_path)
    assert resolve_type_caps(tariffs_doc) == {"submits": 150}
    assert tier_metadata(tariffs_doc).tier_order == ("baseline", "target")


def test_three_tier_saas_eur_json_end_to_end(tmp_path):
    tariffs_doc, _, _ = _run_full_stack(
        PROFILES_DIR / "three_tier_saas_eur.json",
        geo="eu",
        vertical="saas",
        tmp_path=tmp_path,
    )
    assert tariffs_doc["price_list"]["currency"] == "EUR"
    assert tariffs_doc["currency_symbol"] == "€"
    assert resolve_type_caps(tariffs_doc) == {"submits": 100}
    capped = build_capped_option(tariffs_doc, "scale")
    assert capped is not None
    assert capped["cap"] == 100


def test_five_tier_custom_toml_profile_with_fixed_and_multiplier_end_to_end(tmp_path):
    tariffs_doc, _, _ = _run_full_stack(
        PROFILES_DIR / "five_tier_agency.toml",
        geo="tier1",
        vertical="standard",
        tmp_path=tmp_path,
    )
    assert list(tariffs_doc["tariffs"].keys()) == ["pilot", "starter", "growth", "scale", "aggressive"]
    assert Decimal(str(tariffs_doc["tariffs"]["pilot"]["target_amount"])) == Decimal("750")


def test_pipeline_cli_profile_and_manifest_invalidation(tmp_path):
    out_3 = tmp_path / "run_saas"
    rc = cli_main([
        "--domain", "client.example",
        "--competitors", "comp1.example,comp2.example,comp3.example",
        "--outdir", str(out_3),
        "--geo", "eu",
        "--vertical", "saas",
        "--profile", "saas_3tier",
        "--source", "fixture",
    ])
    assert rc == 0
    tariffs_doc = json.loads((out_3 / "tariffs.json").read_text(encoding="utf-8"))
    assert tariffs_doc["tier_order"] == ["starter", "growth", "scale"]
    assert tariffs_doc["price_list"]["currency"] == "EUR"

    # Switching tier_profile on the same outdir must invalidate manifest resume.
    mismatch = run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=out_3,
        source="fixture",
        geo="tier1",
        vertical="standard",
        tier_profile="compact_2tier",
    )
    assert mismatch.status.value == "FAILED"
    assert mismatch.error is not None
    assert "manifest" in mismatch.error.lower() or "settings" in mismatch.error.lower()
