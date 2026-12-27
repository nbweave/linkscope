# -*- coding: utf-8 -*-
"""The specification 3.6 table expressed as an executable matrix.

Each row locks one behavior and diagnostic code from the specification.
Sockets stay blocked. Production modules are not patched: if a row cannot be
triggered, the test records that limitation.
"""

from __future__ import annotations

import json
import math
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Mapping

import pytest

from linkscope.budget.units import preflight_may_start
from linkscope.modules.analysis import ZeroCompetitorMeanError, analyze
from linkscope.modules.classify import OTHER_SHARE_THRESHOLD, classify, other_share
from linkscope.modules.collect import MAX_COMPETITORS, MIN_COMPETITORS, collect
from linkscope.modules.forecast import (
    DEFAULT_POTENTIAL_THRESHOLD,
    ForecastSettings,
    compute_age_difference,
    k_age,
    run_forecast,
)
from linkscope.modules.plan import (
    ANCHOR_CLASSES,
    SOLD_TYPES,
    TARIFF_IDS,
    build_plan,
    normalise_anchor_mix,
)
from linkscope.modules.tariffs import compute_tariffs, min_only_analysis
from linkscope.pipeline.diagnostics import FailureSituation
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.manifest import build_run_manifest
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.base import LimitsAndUsage, PreflightRefused
from linkscope.sources.fixture import FixtureSource
from linkscope.tariffs.assembly import Geo, Vertical, assemble_basket
from linkscope.tariffs.prices import MIN_BUDGET
from tests.offline_ahrefs import block_sockets

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "manual_example"
CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
AHREFS_DAY = date(2026, 8, 17)
STAMP = "2026-08-17T00:00:00Z"
HOME = "https://example.com/"
FOO = "https://example.com/foo"
BAR = "https://example.com/bar"
BAZ = "https://example.com/baz"
WEST_MIN = MIN_BUDGET["tier1"]


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _settings(**overrides: object) -> dict:
    base: dict = {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "monotonicity": True,
        "horizon": 12,
    }
    base.update(overrides)
    return base


def _collect_settings(**overrides: object) -> dict:
    base: dict = {
        "run_id": "bound-collect",
        "geography": {
            "country_code": "US",
            "region": None,
            "language_code": "en",
            "price_geo": "tier1",
        },
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
    }
    base.update(overrides)
    return base


def _run(
    tmp_path: Path,
    *,
    domain: str = CLIENT,
    competitors: list[str] | tuple[str, ...] | None = RIVALS3,
    source: object | None = None,
    **kwargs: object,
) -> PipelineResult:
    settings = kwargs.pop("settings", None)
    if settings is None:
        settings = _settings()
    if source is None:
        source = FixtureSource()
    requested_competitors = list(competitors) if competitors is not None else None
    if kwargs.get("force_from") and any(tmp_path.glob("*.json")):
        cfg = parse_pipeline_settings(settings)
        if kwargs.get("g_basis"):
            cfg.g_basis = str(kwargs["g_basis"])
        manifest = build_run_manifest(
            domain=domain,
            competitors=requested_competitors,
            source=source,
            settings=cfg,
            page_checks=kwargs.get("page_checks"),
            reference_mode=bool(kwargs.get("reference_mode", False)),
            run_id="boundary-import",
        )
        write_json_atomic(tmp_path / "run-manifest.json", manifest)
    return run_pipeline(
        domain,
        requested_competitors,
        settings,
        outdir=tmp_path,
        source=source,
        **kwargs,
    )


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _codes_of(items: object) -> set[str]:
    if items is None:
        return set()
    if isinstance(items, PipelineResult):
        return items.codes()
    diagnostic_codes = getattr(items, "diagnostic_codes", None)
    if callable(diagnostic_codes):
        return set(diagnostic_codes())
    if isinstance(items, Mapping):
        bag = items.get("diagnostics")
    else:
        bag = getattr(items, "diagnostics", items)
    out: set[str] = set()
    for item in bag or ():
        if isinstance(item, dict):
            code = item.get("code")
        else:
            code = getattr(item, "code", None)
        if code is None:
            continue
        out.add(code.value if hasattr(code, "value") else str(code))
    return out


def _metrics(**values: float) -> dict:
    base = {
        "backlinks": 100,
        "referring_domains": 50,
        "referring_domains_non_spam": 40,
        "url_rating": 10,
        "domain_rating": 20,
        "url_traffic": 1000,
        "keywords": 30,
        "dofollow_share": 0.6,
        "nofollow_share": 0.4,
        "links_growth": 10,
        "referring_domains_growth": 5,
        "referring_domains_growth_non_spam": 3,
    }
    base.update(values)
    return base


def _minimal_raw(client: dict, competitors: list[dict]) -> dict:
    client_domain = client["domain"]
    domains = {client_domain: {**client, "role": "client"}}
    names: list[str] = []
    for row in competitors:
        names.append(row["domain"])
        domains[row["domain"]] = {**row, "role": "competitor"}
    return {
        "client": {"domain": client_domain},
        "competitors": names,
        "domains": domains,
    }


def _qty(**kwargs: int) -> dict[str, int]:
    base = {kind: 0 for kind in SOLD_TYPES}
    base.update(kwargs)
    return base


def _plan_tariffs() -> dict:
    def block(quantities: dict[str, int]) -> dict:
        return {
            "quantities": _qty(**quantities),
            "unit_prices": {
                "crowd": 6,
                "articles": 270,
                "submits": 2.5,
                "regional_directory": 6,
            },
            "total": 1,
            "in_budget_range": True,
        }

    return {
        "schema_version": "1.0.0",
        "run_id": "bound-plan",
        "produced_at": STAMP,
        "settings": {
            "geography": {
                "price_geo": "tier1",
                "country_code": "US",
                "language_code": "en",
            },
            "currency": "USD",
            "vertical": "standard",
            "horizon_months": 12,
            "monotonicity": True,
        },
        "tariffs": {
            "starter": block({"crowd": 4, "submits": 8}),
            "standard": block({"crowd": 4, "submits": 8}),
            "growth": block({"crowd": 4, "submits": 8}),
            "scale": block({"crowd": 4, "submits": 8}),
        },
    }


def _plan_raw(
    *,
    keywords: list[dict] | None = None,
    structure: list[str] | None = None,
    backlinks: int = 40,
) -> dict:
    client: dict = {
        "domain": "example.com",
        "metrics": {"backlinks": backlinks},
        "organic_keywords": keywords or [],
    }
    if structure is not None:
        client["site_structure"] = {
            "available": bool(structure),
            "source": "sitemap" if structure else "none",
            "pages": [{"url": url} for url in structure],
        }
    return {
        "schema_version": "1.0.0",
        "run_id": "bound-plan",
        "produced_at": STAMP,
        "client": client,
        "competitors": [{"domain": "comp0.com"}],
    }


def _kw(keyword: str, url: str, position: int, volume: int) -> dict:
    return {
        "keyword": keyword,
        "best_position": position,
        "best_position_url": url,
        "volume": volume,
    }


def _checks(*urls: str, **overrides: dict) -> list[dict]:
    rows = []
    for url in urls:
        item = {
            "url": url,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "checked_at": STAMP,
        }
        extra = overrides.get(url)
        if extra:
            item.update(extra)
        rows.append(item)
    return rows


def _forecast_bag(**overrides: object) -> dict:
    bag = {
        "client_organic_traffic": 8000.0,
        "average_competitor_organic_traffic": 16000.0,
        "age_difference_years": 0.0,
        "assortment_ratio": 1.0,
        "link_mass_ratio": 1.0,
        "client_donors": 500.0,
        "average_competitor_donors": 500.0,
    }
    bag.update(overrides)
    return {"forecast_inputs": bag, "run_id": "bound-forecast"}


def _forecast_tariffs() -> dict:
    return {
        "volume": {"k": 0.625, "D": 25.0, "L": 40.0, "N": 12, "G": 0.0},
        "tariffs": {
            "starter": {"L": 10.0},
            "standard": {"L": 25.0},
            "growth": {"L": 50.0},
            "scale": {"L": 40.0},
        },
    }


def _client_gaming_competitors() -> list[str]:
    raw = json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8"))
    return list(raw["competitors"])


class LowBalanceSource(FixtureSource):
    """Healthy fixture with fewer remaining units than one report requires."""

    def limits_and_usage(self) -> LimitsAndUsage:
        return LimitsAndUsage(
            subscription="standard",
            units_limit_workspace=10_000,
            units_usage_workspace=9_500,
            units_limit_api_key=None,
            units_usage_api_key=0,
            usage_reset_date=date(2026, 9, 14),
            remaining=500,
            reset_day=14,
        )


# ---------------------------------------------------------------------------
# 1. Zero competitor mean -> FAILED.
# ---------------------------------------------------------------------------


def test_01_zero_competitor_mean_traffic_analyze() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(url_traffic=1)},
        [
            {"domain": "a.com", **_metrics(url_traffic=0, referring_domains=5)},
            {"domain": "b.com", **_metrics(url_traffic=0, referring_domains=5)},
            {"domain": "d.com", **_metrics(url_traffic=0, referring_domains=5)},
        ],
    )
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {})
    assert exc.value.metric == "url_traffic"
    assert exc.value.result_status is ResultStatus.FAILED


def test_01_zero_competitor_mean_domains_analyze() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(referring_domains=0)},
        [
            {"domain": "a.com", **_metrics(referring_domains=0, url_traffic=10)},
            {"domain": "b.com", **_metrics(referring_domains=0, url_traffic=10)},
            {"domain": "d.com", **_metrics(referring_domains=0, url_traffic=10)},
        ],
    )
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {})
    assert exc.value.metric == "referring_domains"
    assert exc.value.result_status is ResultStatus.FAILED


def test_01_zero_competitor_mean_forecast_failed() -> None:
    result = run_forecast(
        _forecast_bag(average_competitor_organic_traffic=0.0),
        _forecast_tariffs(),
        ForecastSettings(run_id="zero-mean"),
    )
    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert result.error
    assert "нулю" in result.error or "zero" in result.error.lower()


def test_01_zero_competitor_mean_pipeline_failed(tmp_path: Path) -> None:
    raw = {
        "schema_version": "1.0.0",
        "run_id": "zero-mean",
        "client": {
            "domain": "c.test",
            "metrics": {
                "url_traffic": {"available": True, "value": 10},
                "organic_traffic": {"available": True, "value": 10},
                "referring_domains": {"available": True, "value": 10},
            },
        },
        "competitors": [
            {
                "domain": name,
                "metrics": {
                    "url_traffic": {"available": True, "value": 0},
                    "organic_traffic": {"available": True, "value": 0},
                    "referring_domains": {"available": True, "value": 5},
                },
            }
            for name in ("a.com", "b.com", "d.com")
        ],
        "competitor_count": 3,
        "settings": _settings(),
    }
    _write(tmp_path / "raw.json", raw)
    _write(
        tmp_path / "classified.json",
        {"schema_version": "1.0.0", "run_id": "zero-mean", "donors": [], "diagnostics": []},
    )
    result = _run(
        tmp_path,
        domain="c.test",
        competitors=["a.com", "b.com", "d.com"],
        force_from="analyze",
        stop_after="analyze",
    )
    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.ZERO_COMPETITOR_MEAN
    assert not (tmp_path / "analysis.json").exists()
    assert result.generation_passed is False


# ---------------------------------------------------------------------------
# 2. Client has zero referring domains.
# ---------------------------------------------------------------------------


def test_02_client_zero_rd_omits_dynamics_12_13() -> None:
    raw = _minimal_raw(
        {
            "domain": "c.test",
            **_metrics(
                referring_domains=0,
                referring_domains_non_spam=0,
                referring_domains_growth=0,
                referring_domains_growth_non_spam=0,
            ),
        },
        [
            {"domain": "a.com", **_metrics(referring_domains=10, url_traffic=10)},
            {"domain": "b.com", **_metrics(referring_domains=10, url_traffic=10)},
            {"domain": "d.com", **_metrics(referring_domains=10, url_traffic=10)},
        ],
    )
    result = analyze(raw, {})
    dyn = result.schema["client"]["metrics"]["dynamics_f"]
    dyn_ns = result.schema["client"]["metrics"]["dynamics_f_non_spam"]
    assert dyn["available"] is False
    assert dyn["value"] is None
    assert "zero referring domains" in str(dyn["absence_reason"])
    assert dyn_ns["available"] is False
    assert dyn_ns["value"] is None
    assert result.methods["c.test"]["dynamics_f"] == "omitted"
    assert result.methods["c.test"]["dynamics_f_non_spam"] == "omitted"


def test_02_client_zero_rd_skips_nature_cap_uses_geo_floor() -> None:
    analysis = min_only_analysis(n_competitors=3, client_rd=0, competitor_rd=200, growth=120)
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert result.volume.client_rd == Decimal("0")
    assert result.volume.nature_cap_applied is False
    assert result.D == Decimal("0")
    assert result.totals()["starter"] == WEST_MIN
    assert result.totals()["scale"] == WEST_MIN
    codes = _codes_of(result)
    assert DiagnosticCode.BUDGET_BELOW_MINIMUM.value in codes
    assert result.diagnostics


# ---------------------------------------------------------------------------
# 3. Missing domain age -> MISSING_DOMAIN_AGE; never substitute zero.
# ---------------------------------------------------------------------------


def test_03_missing_domain_age_collect_does_not_write_zero() -> None:
    collected = collect(
        CLIENT,
        list(RIVALS3),
        _collect_settings(),
        source=FixtureSource(),
        ahrefs_date=AHREFS_DAY,
    )
    assert collected.document is not None
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in _codes_of(collected)
    for profile in [collected.document["client"], *collected.document["competitors"]]:
        age = profile["domain_age"]
        assert age["available"] is False
        assert age["age_years"] is None
        assert age["age_years"] != 0


def test_03_missing_domain_age_excluded_from_mean_zero_not_used() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "domain_age_years": 2},
        [
            {"domain": "a.com", **_metrics(), "domain_age_years": 6},
            {"domain": "b.com", **_metrics(), "domain_age_years": 8},
            {"domain": "d.com", **_metrics()},
        ],
    )
    result = analyze(raw, {})
    age = result.schema["forecast_inputs"]["age_difference_years"]
    assert age["available"] is True
    assert age["value"] == pytest.approx(5)
    assert "d.com" in result.schema["forecast_inputs"]["age_excluded_subjects"]
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in _codes_of(result)
    computed = compute_age_difference(2, {"a.com": 6, "b.com": 8, "d.com": None})
    assert computed.years == pytest.approx(5)
    assert computed.excluded_domains == ("d.com",)


def test_03_all_ages_missing_is_none_not_zero() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics()},
        [
            {"domain": "a.com", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    result = analyze(raw, {})
    age = result.schema["forecast_inputs"]["age_difference_years"]
    assert age["available"] is False
    assert age["value"] is None
    assert age["absence_reason"] == DiagnosticCode.MISSING_DOMAIN_AGE.value
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in _codes_of(result)
    forecast = run_forecast(
        {
            "forecast_inputs": {
                "client_organic_traffic": 8000.0,
                "average_competitor_organic_traffic": 16000.0,
                "link_mass_ratio": 1.0,
                "client_donors": 500.0,
                "average_competitor_donors": 500.0,
            },
            "run_id": "no-age",
        },
        _forecast_tariffs(),
        ForecastSettings(run_id="no-age"),
    )
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in _codes_of(forecast)
    assert forecast.document is not None
    assert forecast.document["model"]["k_age"] is None
    assert forecast.document["model"]["k_age"] != k_age(0.0)


# ---------------------------------------------------------------------------
# 4. Missing indexed pages -> MISSING_INDEXED_PAGES, K=1.
# ---------------------------------------------------------------------------


def test_04_missing_indexed_pages_collect_and_analyze() -> None:
    collected = collect(
        CLIENT,
        list(RIVALS3),
        _collect_settings(),
        source=FixtureSource(),
        ahrefs_date=AHREFS_DAY,
    )
    assert collected.document is not None
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in _codes_of(collected)
    pages = collected.document["client"]["indexed_pages"]
    assert pages["available"] is False
    assert pages["count"] is None
    result = analyze(collected.document, {})
    assortment = result.schema["forecast_inputs"]["assortment_ratio"]
    assert assortment["available"] is False
    assert assortment["value"] is None
    assert assortment["absence_reason"] == DiagnosticCode.MISSING_INDEXED_PAGES.value
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in _codes_of(result)


def test_04_missing_indexed_pages_k_assortment_is_one() -> None:
    forecast = run_forecast(
        {
            "forecast_inputs": {
                "client_organic_traffic": 8000.0,
                "average_competitor_organic_traffic": 16000.0,
                "age_difference_years": 0.0,
                "link_mass_ratio": 1.0,
                "client_donors": 500.0,
                "average_competitor_donors": 500.0,
            },
            "run_id": "no-pages",
        },
        _forecast_tariffs(),
        ForecastSettings(run_id="no-pages"),
    )
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in _codes_of(forecast)
    assert forecast.document is not None
    assert forecast.document["model"]["k_assortment"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 5. Fewer than three competitors -> INSUFFICIENT_COMPETITORS; keep computing.
# ---------------------------------------------------------------------------


def test_05_insufficient_competitors_still_computes() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics()},
        [
            {"domain": "a.com", **_metrics(url_traffic=10)},
            {"domain": "b.com", **_metrics(url_traffic=20)},
        ],
    )
    result = analyze(raw, {})
    assert result.schema["competitor_count"] == 2
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes_of(result)
    assert result.schema["averages"]["url_traffic"]["value"] == pytest.approx(15)
    assert result.schema["gaps"]["url_traffic"]["value"] == pytest.approx(-985)


def test_05_insufficient_competitors_collect_and_pipeline(tmp_path: Path) -> None:
    collected = collect(
        CLIENT,
        ["rival-a.example", "rival-b.example"],
        _collect_settings(),
        source=FixtureSource(),
        ahrefs_date=AHREFS_DAY,
    )
    assert collected.document is not None
    assert collected.document["competitor_count"] == 2
    assert collected.document["competitor_count"] < MIN_COMPETITORS
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes_of(collected)
    result = _run(
        tmp_path,
        competitors=["rival-a.example", "rival-b.example"],
        stop_after="analyze",
    )
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in result.codes()
    assert result.status is ResultStatus.FAILED
    assert not (tmp_path / "raw.json").is_file()
    assert not (tmp_path / "analysis.json").is_file()


# ---------------------------------------------------------------------------
# 6. No organic visibility -> site structure or an empty plan.
# ---------------------------------------------------------------------------


def test_06_no_visibility_uses_site_structure() -> None:
    raw = _plan_raw(keywords=[], structure=[HOME, FOO, BAR, BAZ])
    plan = build_plan(
        raw,
        _plan_tariffs(),
        page_checks=_checks(HOME, FOO, BAR, BAZ),
        produced_at=STAMP,
    )
    urls = {row["url"] for row in plan["first_month"]["standard"]["rows"]}
    assert HOME in urls
    assert urls <= {HOME, FOO, BAR, BAZ}
    assert any(row["quantity"] > 0 for row in plan["first_month"]["standard"]["rows"])


def test_06_no_visibility_no_structure_empty_plan_with_gap() -> None:
    raw = _plan_raw(keywords=[], structure=None)
    raw["client"].pop("site_structure", None)
    plan = build_plan(raw, _plan_tariffs(), produced_at=STAMP)
    for key in TARIFF_IDS:
        assert plan["first_month"][key]["rows"] == []
    details = " ".join(item.get("detail", "") for item in plan.get("diagnostics") or [])
    assert "site_structure" in details
    assert DiagnosticCode.API_PARTIAL_DATA.value in _codes_of(plan)


# ---------------------------------------------------------------------------
# 7. Non-200, noindex, or redirect -> exclude from the plan.
# ---------------------------------------------------------------------------


def test_07_non_200_noindex_redirect_excluded_from_plan() -> None:
    keywords = [
        _kw("buy foo", FOO, 8, 1300),
        _kw("buy bar", BAR, 5, 800),
        _kw("baz deal", BAZ, 12, 500),
        _kw("home brand", HOME, 4, 300),
    ]
    raw = _plan_raw(keywords=keywords, backlinks=80)
    checks = _checks(
        HOME,
        FOO,
        BAR,
        BAZ,
        **{
            FOO: {"response_code": 404},
            BAR: {"indexable": False},
            BAZ: {"has_redirect": True, "redirect_target": "https://example.com/new"},
        },
    )
    plan = build_plan(raw, _plan_tariffs(), page_checks=checks, produced_at=STAMP)
    urls = {row["url"] for key in TARIFF_IDS for row in plan["first_month"][key]["rows"]}
    assert FOO not in urls
    assert BAR not in urls
    assert BAZ not in urls
    assert HOME in urls


# ---------------------------------------------------------------------------
# 8. Anchor shares do not total 100 -> ANCHOR_MIX_ADJUSTED per 9.3.
# ---------------------------------------------------------------------------


def test_08_anchor_mix_adjusted_after_9_3_rule() -> None:
    bands = {
        "unanchored": (Decimal("90"), Decimal("92")),
        "brand": (Decimal("1"), Decimal("2")),
        "exact": (Decimal("1"), Decimal("2")),
        "partial": (Decimal("1"), Decimal("2")),
    }
    mids = {key: (lo + hi) / Decimal("2") for key, (lo, hi) in bands.items()}
    assert sum(mids.values()) != Decimal("100")
    mix = normalise_anchor_mix(bands)
    assert mix.adjusted is True
    assert sum(mix.percent.values()) == Decimal("100")
    for key in ANCHOR_CLASSES:
        lo, hi = bands[key]
        if key == "unanchored":
            assert mix.percent[key] >= hi
        else:
            assert lo <= mix.percent[key] <= hi


def test_08_anchor_mix_adjusted_in_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    import linkscope.modules.plan as plan_mod

    monkeypatch.setattr(
        plan_mod,
        "ANCHOR_BANDS",
        {
            "unanchored": (Decimal("90"), Decimal("92")),
            "brand": (Decimal("1"), Decimal("2")),
            "exact": (Decimal("1"), Decimal("2")),
            "partial": (Decimal("1"), Decimal("2")),
        },
    )
    raw = _plan_raw(
        keywords=[_kw("buy foo", FOO, 8, 1300), _kw("home brand", HOME, 4, 300)],
        backlinks=80,
    )
    plan = build_plan(
        raw,
        _plan_tariffs(),
        page_checks=_checks(HOME, FOO),
        produced_at=STAMP,
    )
    assert DiagnosticCode.ANCHOR_MIX_ADJUSTED.value in _codes_of(plan)


# ---------------------------------------------------------------------------
# 9. Computed Real tariff below Minimum -> BUDGET_BELOW_MINIMUM.
# ---------------------------------------------------------------------------


def test_09_computed_real_cheaper_than_minimum() -> None:
    analysis = min_only_analysis(n_competitors=3)
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert result.D == Decimal("0")
    assert result.volume.G < Decimal("0")
    assert result.totals()["scale"] == WEST_MIN
    assert result.totals()["starter"] == WEST_MIN
    assert DiagnosticCode.BUDGET_BELOW_MINIMUM.value in _codes_of(result)


def test_09_client_budget_below_minimum(tmp_path: Path) -> None:
    analysis = min_only_analysis(n_competitors=3)
    _write(tmp_path / "raw.json", {"client": {"domain": CLIENT}, "competitors": [
        {"domain": "comp0.example"},
        {"domain": "comp1.example"},
        {"domain": "comp2.example"},
    ], "settings": _settings()})
    _write(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    _write(tmp_path / "analysis.json", analysis)
    result = _run(
        tmp_path,
        settings=_settings(
            client_budget=100,
            tariff_targets={
                "starter": 100, "standard": 200, "growth": 300, "scale": 400,
            },
        ),
        stop_after="tariffs",
    )
    assert result.status is ResultStatus.FAILED
    assert "below geo floor" in str(result.error)
    assert not (tmp_path / "tariffs.json").exists()


# ---------------------------------------------------------------------------
# 10. Requested N horizon is unreachable -> HORIZON_UNREACHABLE.
# ---------------------------------------------------------------------------


def test_10_horizon_unreachable_and_actual_horizon_shown() -> None:
    analysis = min_only_analysis(n_competitors=3, client_rd=400, competitor_rd=1000, growth=24)
    metrics = analysis["metrics"]
    for domain, rd, growth in (
        ("comp0.example", 1000, 24),
        ("comp1.example", 1100, 36),
        ("comp2.example", 1200, 48),
    ):
        metrics[domain]["referring_domains"] = rd
        metrics[domain]["referring_domains_non_spam"] = rd
        metrics[domain]["referring_domains_growth"] = growth
        metrics[domain]["referring_domains_growth_non_spam"] = growth
    result = compute_tariffs(
        analysis,
        {"geo": "tier1", "vertical": "standard", "horizon_months": 12},
    )
    assert DiagnosticCode.HORIZON_UNREACHABLE.value in _codes_of(result)
    assert result.volume.horizon_unreachable is True
    assert result.volume.actual_horizon is not None
    assert result.volume.actual_horizon > Decimal("12")
    assert result.volume.N == 13
    assert result.volume.N_requested == 12
    assert result.document["volume"]["N"] == 13


def test_10_horizon_unreachable_client_gaming() -> None:
    analysis = json.loads((FIXTURES / "analysis.json").read_text(encoding="utf-8"))
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "high_competition"})
    assert DiagnosticCode.HORIZON_UNREACHABLE.value in _codes_of(result)


# ---------------------------------------------------------------------------
# 11. Insufficient Ahrefs units -> preflight / PreflightRefused.
# ---------------------------------------------------------------------------


def test_11_preflight_public_api_refuses() -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    source = LowBalanceSource()
    with pytest.raises(PreflightRefused) as exc:
        source.preflight(3, today=AHREFS_DAY, dept_daily_use=0)
    assert exc.value.result.allowed is False
    assert exc.value.result.needed > exc.value.result.remaining_after_dept
    budget = preflight_may_start(
        500,
        AHREFS_DAY,
        n_competitors=3,
        dept_daily_use=0,
    )
    assert budget.allowed is False
    assert budget.reason in {"insufficient_after_dept", "dept_reservation_exceeds_balance"}


def test_11_pipeline_does_not_start_when_preflight_refuses(tmp_path: Path) -> None:
    """TZ 3.6 / 4.4: the report never starts and raw.json is absent."""
    source = LowBalanceSource()
    with pytest.raises(PreflightRefused):
        source.preflight(3, today=AHREFS_DAY, dept_daily_use=0)
    result = _run(tmp_path, source=source, stop_after="collect")
    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.AHREFS_BUDGET_EXHAUSTED
    assert not (tmp_path / "raw.json").exists()
    assert "collect" in result.ran


# ---------------------------------------------------------------------------
# 12. Empty URL -> stop / FAILED.
# ---------------------------------------------------------------------------


def test_12_empty_url_collect_and_pipeline(tmp_path: Path) -> None:
    collected = collect("", list(RIVALS3), _collect_settings())
    assert collected.status is ResultStatus.FAILED
    assert collected.document is None
    assert collected.error
    result = _run(tmp_path, domain="")
    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.EMPTY_URL
    assert result.generation_passed is False
    assert not (tmp_path / "raw.json").exists()
    blank = _run(tmp_path, domain="   ")
    assert blank.status is ResultStatus.FAILED
    assert blank.failure is FailureSituation.EMPTY_URL


# ---------------------------------------------------------------------------
# 13. Additional section 3.6 codes.
# ---------------------------------------------------------------------------


def test_13_tariff_mix_deviates_on_west_white_500() -> None:
    basket = assemble_basket(500, Geo.TIER1, Vertical.STANDARD)
    assert basket.total == Decimal("500")
    assert "TARIFF_MIX_DEVIATES" in basket.warnings
    analysis = min_only_analysis(n_competitors=3)
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert result.totals()["starter"] == WEST_MIN == Decimal("500")
    assert DiagnosticCode.TARIFF_MIX_DEVIATES.value in _codes_of(result)


def test_13_forecast_high_potential_keeps_full_series_above_three() -> None:
    result = run_forecast(
        _forecast_bag(
            client_organic_traffic=500.0,
            average_competitor_organic_traffic=20000.0,
        ),
        _forecast_tariffs(),
        ForecastSettings(run_id="pot-only"),
    )
    assert result.document is not None
    assert result.potential_ratio is not None
    assert result.potential_ratio > DEFAULT_POTENTIAL_THRESHOLD
    assert result.potential_ratio > 3
    assert DEFAULT_POTENTIAL_THRESHOLD == 3.0
    assert result.forecast_mode == "full"
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in _codes_of(result)
    assert DiagnosticCode.FORECAST_POTENTIAL_ONLY.value not in _codes_of(result)
    assert result.document["withheld_reason"] is None
    assert result.document["display_policy"]["potential_threshold"] == 3.0
    assert result.document["display_policy"]["high_potential"] is True
    rows = [
        row for block in (result.document["baseline"], *result.document["by_tariff"].values())
        for row in block.values()
    ]
    assert len(rows) == 20
    for row in rows:
        series = row["monthly_organic_traffic"]
        assert len(series) == 13
        assert series[0] == 500.0
        assert all(math.isfinite(value) and value >= 0 for value in series)


def test_13_outside_calibration_range_n7() -> None:
    competitors = _client_gaming_competitors()
    assert len(competitors) == 7
    assert len(competitors) > MAX_COMPETITORS
    raw = json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8"))
    result = analyze(raw, {})
    assert result.schema["competitor_count"] == 7
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in _codes_of(result)
    assert len(result.schema["competitors"]) == 7
    assert result.schema["averages"]["url_traffic"]["available"] is True


def test_13_outside_calibration_range_n7_pipeline(tmp_path: Path) -> None:
    competitors = _client_gaming_competitors()
    result = _run(
        tmp_path,
        domain="client-gaming.example",
        competitors=competitors,
        source=FixtureSource.from_manual_example(),
        settings=_settings(vertical="high_competition", geo="tier1"),
        reference_mode=True,
        stop_after="analyze",
    )
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in result.codes()
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["competitor_count"] == 7
    assert result.status is not ResultStatus.FAILED


def test_13_api_partial_data_on_partial_fixture() -> None:
    collected = collect(
        CLIENT,
        list(RIVALS3),
        _collect_settings(),
        source=FixtureSource("partial"),
        ahrefs_date=AHREFS_DAY,
    )
    assert collected.document is not None
    assert collected.status is not ResultStatus.FAILED
    assert DiagnosticCode.API_PARTIAL_DATA.value in _codes_of(collected)
    client = collected.document["client"]
    assert client["metrics"]["domain_rating"]["available"] is False
    assert client["metrics"]["referring_domains"]["available"] is False
    assert client["metrics"]["organic_traffic"]["available"] is False
    assert client["metrics"]["organic_keywords_count"]["available"] is True


def test_13_other_share_above_threshold() -> None:
    donors = [
        {
            "url_from": f"https://unknown-{index}.example/page",
            "root_name_source": f"unknown-{index}.example",
            "is_content": False,
            "link_type": "text",
            "is_dofollow": True,
            "is_spam": False,
            "is_lost": False,
            "domain_rating_source": 20,
        }
        for index in range(5)
    ]
    document = classify(
        donors,
        subject_domain="c.test",
        run_id="other-share",
        produced_at=STAMP,
    )
    share = other_share(document["donors"])
    assert share > OTHER_SHARE_THRESHOLD
    assert share > 0.20
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in _codes_of(document)
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(referring_domains=5, referring_domains_non_spam=5)},
        [
            {"domain": "a.com", **_metrics(url_traffic=20)},
            {"domain": "b.com", **_metrics(url_traffic=20)},
            {"domain": "d.com", **_metrics(url_traffic=20)},
        ],
    )
    classified = {
        "donors": [
            {
                "subject_domain": "c.test",
                "donor_domain": f"other-{index}.example",
                "primary_category": "other",
            }
            for index in range(5)
        ]
    }
    analyzed = analyze(raw, classified)
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in _codes_of(analyzed)
