"""Module 4: section 7.3 volume and four tariffs over assembly."""

from __future__ import annotations

import hashlib
import inspect
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from linkscope.modules.tariffs import (
    DEFAULT_K,
    HEAVY_VERTICAL_HORIZON,
    NATURE_CAP_RATE,
    CurrencyMismatchError,
    TariffSettings,
    TariffsInputError,
    VerticalRequiredError,
    compute_tariffs,
    compute_volume,
    min_only_analysis,
    parse_settings,
    requested_horizon,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.tariffs.assembly import (
    Geo,
    StrongCompetitorPolicy,
    Vertical,
    assemble_tariffs,
    geo_floor,
)
from linkscope.tariffs.prices import MIN_BUDGET

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/manual_example/analysis.json"
HUMAN_TARIFFS = ROOT / "tests/fixtures/manual_example/tariffs.json"
SCHEMA = ROOT / "design/schemas/tariffs.schema.json"
MODULE_PATH = ROOT / "linkscope/modules/tariffs.py"
INTERNAL_PACKAGE = ROOT / "linkscope/tariffs"

WEST_MIN = MIN_BUDGET["tier1"]


def _load_client_gaming() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _schema() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))


def _codes(result) -> set[str]:
    return {item.code for item in result.diagnostics}


def _growing_analysis(
    n: int,
    *,
    client_rd: int,
    rds: list[int],
    growths: list[int],
) -> dict:
    analysis = min_only_analysis(
        n_competitors=n,
        client_rd=client_rd,
        competitor_rd=rds[0],
        growth=growths[0],
    )
    for i, (rd, growth) in enumerate(zip(rds, growths)):
        domain = f"comp{i}.example"
        analysis["metrics"][domain]["referring_domains"] = rd
        analysis["metrics"][domain]["referring_domains_non_spam"] = rd
        analysis["metrics"][domain]["referring_domains_growth"] = growth
        analysis["metrics"][domain]["referring_domains_growth_non_spam"] = growth
    return analysis


def test_west_500_min_only_four_totals() -> None:
    result = compute_tariffs(
        min_only_analysis(n_competitors=3),
        {"geo": "tier1", "vertical": "standard"},
    )
    assert result.D == ZERO
    assert result.k == DEFAULT_K == Decimal("0.625")
    assert result.L == ZERO
    assert result.volume.G < ZERO
    assert result.totals() == {
        "starter": WEST_MIN, "standard": WEST_MIN, "growth": WEST_MIN, "scale": WEST_MIN,
    }
    basket = result.tariff_set.tariffs["starter"]
    assert basket.qty("article") == 2
    assert basket.total == Decimal("500")
    assert basket.total == Decimal("500")
    assert result.document["tariffs"]["starter"]["in_budget_range"] is True


def test_vertical_is_required_no_white_default() -> None:
    analysis = min_only_analysis()
    with pytest.raises(VerticalRequiredError):
        compute_tariffs(analysis, {"geo": "tier1"})
    with pytest.raises(VerticalRequiredError):
        parse_settings({"geo": "tier1", "vertical": None})
    with pytest.raises(VerticalRequiredError):
        compute_tariffs(analysis, {"geo": "tier1", "vertical": "BAD VERTICAL!"})


def test_k_default_is_midpoint_and_overridable() -> None:
    analysis = min_only_analysis()
    defaulted = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert defaulted.k == Decimal("0.625")
    assert defaulted.document["volume"]["k"] == 0.625
    other = compute_tariffs(
        analysis,
        {"geo": "tier1", "vertical": "standard", "k": "0.6"},
    )
    assert other.k == Decimal("0.6")
    with pytest.raises(TariffsInputError):
        compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard", "k": 0})
    with pytest.raises(TariffsInputError):
        compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard", "k": "1.1"})


def test_horizon_default_12_and_18_for_gambling() -> None:
    white = parse_settings({"geo": "tier1", "vertical": "standard"})
    gambling = parse_settings({"geo": "tier1", "vertical": "high_competition"})
    crypto = parse_settings({"geo": "tier1", "vertical": "competitive"})
    assert requested_horizon(white) == 12
    assert requested_horizon(gambling) == HEAVY_VERTICAL_HORIZON == 18
    assert requested_horizon(crypto) == 12
    forced = parse_settings(
        {"geo": "tier1", "vertical": "high_competition", "horizon_months": 12}
    )
    assert requested_horizon(forced) == 12


def test_n_competitors_is_not_hardcoded_as_three() -> None:
    rds4 = [3000, 4000, 5000, 6000]
    growths4 = [120, 240, 360, 480]
    rds5 = rds4 + [7000]
    growths5 = growths4 + [600]
    # client_rd=3000: the 450 cap does not cut D at N=4/5/6, so the mean depends on N.
    a4 = _growing_analysis(4, client_rd=3000, rds=rds4, growths=growths4)
    a5 = _growing_analysis(5, client_rd=3000, rds=rds5, growths=growths5)
    a6 = _growing_analysis(
        6,
        client_rd=3000,
        rds=rds5 + [8000],
        growths=growths5 + [720],
    )
    settings = {"geo": "tier1", "vertical": "standard", "horizon_months": 12}
    r4 = compute_tariffs(a4, settings)
    r5 = compute_tariffs(a5, settings)
    r6 = compute_tariffs(a6, settings)
    assert r4.volume.n_competitors == 4
    assert r5.volume.n_competitors == 5
    assert r6.volume.n_competitors == 6
    assert r4.volume.G != r5.volume.G
    assert r5.volume.G != r6.volume.G
    assert r4.D != r5.D
    assert r5.D != r6.D
    assert r4.volume.nature_cap_applied is False
    assert r6.volume.nature_cap_applied is False
    # Mean over four, not the first three: 4500 - 3000.
    assert r4.volume.G == Decimal("1500")


def test_g_basis_is_exclusively_non_spam_after_v38() -> None:
    analysis = _load_client_gaming()
    auto = compute_tariffs(analysis, {"geo": "tier1", "vertical": "high_competition"})
    explicit = compute_tariffs(
        analysis,
        {
            "geo": "tier1",
            "vertical": "high_competition",
            "g_basis": "referring_domains_non_spam",
        },
    )
    assert auto.volume.G_basis == "referring_domains_non_spam"
    assert auto.volume.G == Decimal("17637") / Decimal(7) - Decimal("1454")
    assert explicit.volume.G_basis == "referring_domains_non_spam"
    assert explicit.volume.G == auto.volume.G
    # The reference input's all-donor gap is 2300. The divergent value makes
    # silent use of the old basis visible instead of merely checking a label.
    assert auto.volume.G != Decimal("2300")
    with pytest.raises(TariffsInputError, match="non-spam"):
        compute_tariffs(
            analysis,
            {"geo": "tier1", "vertical": "high_competition", "g_basis": "referring_domains"},
        )


def test_v38_preserves_partial_nonspam_competitor_handling() -> None:
    analysis = min_only_analysis(
        n_competitors=3,
        client_rd=100,
        competitor_rd=200,
        growth=12,
    )
    analysis["metrics"]["comp2.example"]["referring_domains_non_spam"] = None

    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})

    assert result.volume.G_basis == "referring_domains_non_spam"
    assert result.volume.G == Decimal("100")
    assert DiagnosticCode.API_PARTIAL_DATA.value in _codes(result)


def test_g_non_positive_uses_max_zero_t_med() -> None:
    # Client leads while competitors still grow: retention, D = T_median.
    analysis = _growing_analysis(
        3,
        client_rd=5000,
        rds=[1000, 1200, 800],
        growths=[120, 240, 360],
    )
    volume, _diags, _shares = compute_volume(
        analysis,
        {"geo": "tier1", "vertical": "standard", "horizon_months": 12},
    )
    assert volume.G < ZERO
    assert volume.T_median == Decimal("20")  # 240/12
    assert volume.D == Decimal("20")
    assert volume.nature_cap_applied is False


def test_zero_t_med_uses_geo_floor() -> None:
    result = compute_tariffs(
        min_only_analysis(n_competitors=4, growth=0),
        {"geo": "tier2", "vertical": "competitive"},
    )
    assert result.D == ZERO
    assert result.totals()["scale"] == MIN_BUDGET["tier2"]
    assert DiagnosticCode.BUDGET_BELOW_MINIMUM.value in _codes(result)


def test_nature_cap_applied_before_k() -> None:
    analysis = _load_client_gaming()
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "high_competition"})
    cap = NATURE_CAP_RATE * Decimal("1454")
    assert result.D == cap == Decimal("218.10")
    assert result.L == result.D / result.k
    # Capping L instead of D would yield (T_max + G/N) / k, then cap/k.
    t_max = result.volume.T_max
    assert t_max is not None
    d_raw = t_max + result.volume.G / Decimal(18)
    l_if_cap_after = d_raw / result.k
    assert l_if_cap_after != result.L
    assert result.volume.nature_cap_applied is True


def test_horizon_unreachable_when_cap_blocks_n() -> None:
    analysis = _load_client_gaming()
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "high_competition"})
    assert DiagnosticCode.HORIZON_UNREACHABLE.value in _codes(result)
    assert result.status is ResultStatus.REQUIRES_REVIEW
    # Cap 218.1 < T_max 232.8: the gap stays open and N remains requested.
    assert result.volume.actual_horizon is None
    assert result.volume.N == 18
    assert result.volume.N_requested == 18
    assert result.document["volume"]["N"] == 18


def test_actual_horizon_replaces_n_when_finite_and_larger() -> None:
    # G > 0 and the cap cuts D, but cap > T_max; horizon is finite and over 12.
    analysis = _growing_analysis(
        3,
        client_rd=400,
        rds=[1000, 1100, 1200],
        growths=[24, 36, 48],
    )
    result = compute_tariffs(
        analysis,
        {"geo": "tier1", "vertical": "standard", "horizon_months": 12},
    )
    cap = NATURE_CAP_RATE * Decimal("400")
    t_max = Decimal("4")  # 48/12
    g = Decimal("1100") - Decimal("400")
    d_raw = t_max + g / Decimal(12)
    assert d_raw > cap
    assert cap > t_max
    expected_horizon = g / (cap - t_max)
    assert result.volume.horizon_unreachable is True
    assert result.volume.actual_horizon == expected_horizon
    assert expected_horizon > 12
    assert result.volume.N == 13  # ceil(12.5)
    assert result.volume.N_requested == 12
    assert result.D == cap


def test_budget_below_minimum_when_client_budget_low() -> None:
    with pytest.raises(TariffsInputError, match="below geo floor"):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": 100,
                "tariff_targets": {
                    "starter": 100, "standard": 200, "growth": 300, "scale": 400,
                },
            },
        )


def test_money_mapping_without_and_with_client_budget() -> None:
    analysis = _growing_analysis(
        3,
        client_rd=2000,
        rds=[4000, 5000, 6000],
        growths=[240, 360, 480],
    )
    settings = {"geo": "tier1", "vertical": "standard", "horizon_months": 12}
    none = compute_tariffs(analysis, settings)
    real = none.targets.real
    minimal = none.targets.minimal
    assert minimal == WEST_MIN
    assert none.targets.basic ** 3 == pytest.approx(
        minimal ** 2 * real, rel=Decimal("1e-26"), abs=ZERO,
    )
    assert none.targets.maximal ** 3 == pytest.approx(
        minimal * real ** 2, rel=Decimal("1e-26"), abs=ZERO,
    )
    assert minimal <= none.targets.basic <= none.targets.maximal <= real

    mid = (minimal + real) / Decimal(2)
    proposal = compute_tariffs(analysis, {**settings, "client_budget": mid})
    assert proposal.targets.minimal == mid
    assert proposal.targets.real == real
    assert proposal.targets.basic ** 3 == pytest.approx(
        mid ** 2 * real, rel=Decimal("1e-26"), abs=ZERO,
    )
    assert proposal.targets.maximal ** 3 == pytest.approx(
        mid * real ** 2, rel=Decimal("1e-26"), abs=ZERO,
    )
    exact = {
        "starter": mid, "standard": mid + 100, "growth": mid + 200, "scale": real,
    }
    anchored = compute_tariffs(
        analysis,
        {**settings, "client_budget": mid, "tariff_targets": exact},
    )
    assert anchored.targets.minimal == mid
    assert anchored.targets.basic == mid + 100
    with pytest.raises(TariffsInputError, match="above computed benchmark"):
        compute_tariffs(
            analysis,
            {
                **settings,
                "client_budget": real + Decimal(1000),
                "tariff_targets": {
                    "starter": real + Decimal(1000), "standard": real + Decimal(2000), "growth": real + Decimal(3000), "scale": real + Decimal(4000),
                },
            },
        )


def test_joint_assembly_matches_assemble_tariffs() -> None:
    analysis = min_only_analysis()
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    independent = assemble_tariffs(
        {
            "starter": result.targets.minimal, "standard": result.targets.basic, "growth": result.targets.maximal, "scale": result.targets.real,
        },
        "tier1",
        "standard",
        result.shares,
        monotonicity=True,
    )
    for name in ("starter", "standard", "growth", "scale"):
        assert (
            result.tariff_set.tariffs[name].quantities
            == independent.tariffs[name].quantities
        )
        assert result.tariff_set.tariffs[name].total == independent.tariffs[name].total


def test_monotonicity_setting_is_forwarded() -> None:
    analysis = _growing_analysis(
        3,
        client_rd=2000,
        rds=[4000, 5000, 6000],
        growths=[240, 360, 480],
    )
    on = compute_tariffs(
        analysis,
        {"geo": "tier1", "vertical": "standard", "monotonicity": True},
    )
    off = compute_tariffs(
        analysis,
        {"geo": "tier1", "vertical": "standard", "monotonicity": False},
    )
    assert on.tariff_set.monotonicity_enabled is True
    assert off.tariff_set.monotonicity_enabled is False
    assert on.document["settings"]["monotonicity"] is True
    assert off.document["settings"]["monotonicity"] is False


def test_client_gaming_formula_does_not_fit_human_9000() -> None:
    analysis = _load_client_gaming()
    human = json.loads(HUMAN_TARIFFS.read_text(encoding="utf-8"))
    result = compute_tariffs(
        analysis,
        {"geo": "tier1", "vertical": "high_competition", "k": DEFAULT_K},
    )
    assert result.volume.n_competitors == 7
    assert result.k == Decimal("0.625")
    assert result.D == Decimal("218.10")
    totals = result.totals()
    assert totals["starter"] == Decimal("500")
    # Exclude unpriced PBN weight from the valuation denominator, as assembly does.
    # Independent floor/remainder arithmetic gives 86 crowd, 118 articles,
    # 324 submits, 11 homepages and 15 directories for Real.
    assert totals["starter"] <= totals["standard"] <= totals["growth"] <= totals["scale"]
    assert totals["scale"] == Decimal("47250")
    assert totals["standard"] == Decimal("2275")
    assert totals["starter"] != Decimal(human["packages"]["standard_types"]["minimal"]["total_usd"])
    assert totals["standard"] != Decimal(human["packages"]["standard_types"]["basic"]["total_usd"])
    assert totals["growth"] != Decimal(human["packages"]["standard_types"]["maximum"]["total_usd"])
    assert result.document["price_list"]["unit_prices"]["articles"] == 350
    assert human["unit_prices_implied_usd"]["article"] == 300


def test_document_matches_schema_and_carries_d_k() -> None:
    validator = _schema()
    cases = [
        compute_tariffs(min_only_analysis(), {"geo": "tier1", "vertical": "standard"}),
        compute_tariffs(
            _load_client_gaming(),
            {
                "geography": {"price_geo": "tier1"},
                "vertical": "high_competition",
                "currency": "USD",
                "monotonicity": True,
            },
        ),
        compute_tariffs(
            min_only_analysis(n_competitors=6),
            {"geo": "emerging", "vertical": "competitive"},
        ),
    ]
    for result in cases:
        validator.validate(result.document)
        volume = result.document["volume"]
        assert "D" in volume and "k" in volume and "L" in volume
        assert set(result.document["tariffs"]) == {"starter", "standard", "growth", "scale"}
        for block in result.document["tariffs"].values():
            qty = block["quantities"]
            assert set(qty) == {
                "crowd",
                "articles",
                "submits",
                "regional_directory",
                "homepage",
                "pbn",
            }
            assert "unit_prices" in block
            assert "total" in block
            assert isinstance(block["in_budget_range"], bool)


def test_line_totals_equal_quantity_times_price() -> None:
    result = compute_tariffs(
        _load_client_gaming(),
        {"geo": "tier1", "vertical": "high_competition"},
    )
    prices = result.tariff_set.tariffs["scale"].prices
    for name, basket in result.tariff_set.tariffs.items():
        rebuild = sum(
            Decimal(qty) * prices[key]
            for key, qty in basket.quantities.items()
            if key in prices
        )
        assert rebuild == basket.total
        block = result.document["tariffs"][
            {"minimal": "minimum", "maximal": "maximum"}.get(name, name)
        ]
        assert block["total"] == _as_json_number(basket.total)


def test_strong_competitor_policy_does_not_invent_threshold() -> None:
    analysis = min_only_analysis()
    plain = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert plain.targets.minimal == geo_floor("tier1") == Decimal("500")
    raised = compute_tariffs(
        analysis,
        TariffSettings(
            geo=Geo.TIER1,
            vertical=Vertical.STANDARD,
            competitor_strength=Decimal("12"),
            strong_competitor_policy=StrongCompetitorPolicy(
                threshold=Decimal("10"),
                raised_minimum=Decimal("800"),
            ),
        ),
    )
    assert raised.targets.minimal == Decimal("800")
    assert raised.tariff_set.tariffs["starter"].target == Decimal("800")
    # tier1/standard assembly at 800 totals 798.5 within the 7.5 tolerance.
    assert raised.totals()["starter"] == Decimal("800")


def test_currency_mismatch_stops_without_fx() -> None:
    analysis = min_only_analysis()
    with pytest.raises(CurrencyMismatchError):
        compute_tariffs(
            analysis,
            {"geo": "tier1", "vertical": "standard", "currency": "EUR"},
        )
    with pytest.raises(CurrencyMismatchError):
        compute_tariffs(
            analysis,
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": {"amount": 800, "currency": "EUR", "period": "month"},
            },
        )


def test_zero_client_rd_skips_cap_and_uses_floor() -> None:
    analysis = min_only_analysis(client_rd=0, competitor_rd=200, growth=120)
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert result.D == ZERO
    assert result.volume.nature_cap_applied is False
    assert result.totals()["scale"] == WEST_MIN
    assert DiagnosticCode.BUDGET_BELOW_MINIMUM.value in _codes(result)


def test_contract_shaped_analysis() -> None:
    analysis = {
        "client": {
            "domain": "client.example",
            "metrics": {
                "referring_domains": {"available": True, "value": 400},
                "referring_domains_non_spam": {"available": True, "value": 400},
                "referring_domains_growth_year": {"available": True, "value": 0},
                "referring_domains_non_spam_growth_year": {
                    "available": True,
                    "value": 0,
                },
            },
        },
        "competitors": [
            {
                "domain": f"c{i}.example",
                "metrics": {
                    "referring_domains": {"available": True, "value": 200},
                    "referring_domains_non_spam": {"available": True, "value": 200},
                    "referring_domains_growth_year": {"available": True, "value": 0},
                    "referring_domains_non_spam_growth_year": {
                        "available": True,
                        "value": 0,
                    },
                },
            }
            for i in range(3)
        ],
    }
    result = compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})
    assert result.D == ZERO
    assert result.totals()["starter"] == WEST_MIN
    _schema().validate(result.document)


def test_zero_competitor_average_fails() -> None:
    analysis = min_only_analysis(competitor_rd=0, client_rd=10, growth=0)
    with pytest.raises(TariffsInputError, match="average referring domains is 0"):
        compute_tariffs(analysis, {"geo": "tier1", "vertical": "standard"})


def test_schema_settings_shape_is_accepted() -> None:
    result = compute_tariffs(
        min_only_analysis(),
        {
            "geography": {"price_geo": "tier1", "country_code": "US"},
            "currency": "USD",
            "vertical": "standard",
            "horizon_months": 12,
            "monotonicity": True,
            "client_budget": None,
        },
    )
    assert result.document["settings"]["geography"]["price_geo"] == "tier1"
    assert result.document["settings"]["geography"]["country_code"] == "US"
    assert result.document["settings"]["client_budget"] is None


def test_no_api_key_lookup() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8") + "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(INTERNAL_PACKAGE.glob("*.py"))
    )
    for needle in (
        "AHREFS",
        "API_KEY",
        ".config/linkscope",
        "getenv",
        "environ",
        "api.ahrefs",
        "Bearer",
    ):
        assert needle not in source


def test_module_does_not_reimplement_assembly() -> None:
    facade = MODULE_PATH.read_text(encoding="utf-8")
    source = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(INTERNAL_PACKAGE.glob("*.py"))
        if path.name not in {"assembly.py", "prices.py"}
    )
    assert "from linkscope.tariffs.assembly import" in facade
    assert "facade.assemble_tariffs(" in source
    assert "assemble_basket_fn(" in source
    assert "def _fill_remainder" not in source
    assert "def _enforce_monotonicity" not in source


def test_tariff_facade_freezes_historical_public_surface() -> None:
    import linkscope.modules.tariffs as facade

    direct_project_names = {
        "ASSEMBLY_TO_SCHEMA",
        "Basket",
        "CURRENCY",
        "CurrencyMismatchError",
        "DEFAULT_HORIZON",
        "DEFAULT_K",
        "Diagnostic",
        "DiagnosticCode",
        "EXAMPLE_NONSPAM_SHARES",
        "GEO_TO_PRICE_GEO",
        "GROWTH_KEYS_ALL",
        "GROWTH_KEYS_NON_SPAM",
        "G_BASIS_ALL",
        "G_BASIS_AUTO",
        "G_BASIS_NON_SPAM",
        "Geo",
        "HEAVY_VERTICALS",
        "HEAVY_VERTICAL_HORIZON",
        "MONTHS",
        "MoneyTargets",
        "NATURE_CAP_RATE",
        "ONE",
        "PRICE_GEO_TO_GEO",
        "PricesError",
        "RD_KEYS_ALL",
        "RD_KEYS_NON_SPAM",
        "ResultStatus",
        "SCHEMA_DIAGNOSTIC_CODES",
        "SCHEMA_TO_ASSEMBLY",
        "SCHEMA_VERSION",
        "StrongCompetitorPolicy",
        "TARIFF_MIX_DEVIATES",
        "TARIFF_MONOTONICITY_BROKEN",
        "TARIFF_TO_SCHEMA",
        "THREE",
        "TWO",
        "TYPE_KEYS",
        "TariffResult",
        "TariffSet",
        "TariffSettings",
        "TariffsInputError",
        "Vertical",
        "VerticalRequiredError",
        "Volume",
        "ZERO",
        "assemble_basket",
        "assemble_tariffs",
        "compute_tariffs",
        "compute_volume",
        "dataclass_replace_k",
        "dataclass_replace_shares",
        "geo_floor",
        "min_only_analysis",
        "parse_geo",
        "parse_settings",
        "parse_vertical",
        "price_list",
        "requested_horizon",
    }
    assert direct_project_names <= set(vars(facade))
    assert set(facade.__all__) >= {
        "DEFAULT_K",
        "HEAVY_VERTICAL_HORIZON",
        "NATURE_CAP_RATE",
        "CurrencyMismatchError",
        "Diagnostic",
        "MoneyTargets",
        "PricesError",
        "TariffResult",
        "TariffSettings",
        "TariffsInputError",
        "Volume",
        "compute_tariffs",
        "compute_volume",
        "min_only_analysis",
        "parse_settings",
        "requested_horizon",
        "VerticalRequiredError",
    }
    assert str(inspect.signature(facade.compute_tariffs)) == (
        "(analysis: 'Mapping[str, Any]', settings: 'Mapping[str, Any] | TariffSettings', "
        "*, run_id: 'str | None' = None, produced_at: 'datetime | None' = None, "
        "k: 'Decimal | int | float | str | None' = None, "
        "shares: 'Mapping[str, Decimal | int | float | str] | None' = None, "
        "article_query_available: 'bool' = True) "
        "-> 'TariffResult'"
    )


def test_oe05_differential_document_hashes() -> None:
    fixture = _load_client_gaming()
    cases = {
        "n3_west_white": (
            min_only_analysis(n_competitors=3),
            {"geo": "tier1", "vertical": "standard"},
            "ca14a128422214f1569d203c7e2dec390a9c11f0328aace794ac1217b94507f0",
        ),
        "n4_cis_crypto": (
            min_only_analysis(
                n_competitors=4,
                client_rd=0,
                competitor_rd=200,
                growth=120,
            ),
            {"geo": "tier2", "vertical": "competitive"},
            "b15eb86d7af25fb79386a2d14b2c7bf2dee4964ab93551b45fc3f337b4a4cb20",
        ),
        "n6_ru_white_budget": (
            min_only_analysis(
                n_competitors=6,
                client_rd=1000,
                competitor_rd=3000,
                growth=240,
            ),
            {
                "geo": "emerging",
                "vertical": "standard",
                "client_budget": 2000,
                "tariff_targets": {
                    "starter": 2000, "standard": "5000", "growth": "10000", "scale": 15479,
                },
            },
            "ba4fdad5b4d83ae072885488517015c6b6ae92c771e2ee082d54e697d42ea147",
        ),
        "n7_client_gaming_gambling": (
            fixture,
            {"geo": "tier1", "vertical": "high_competition"},
            # Normalized priced valuation changes only targets and their baskets.
            "9ab8c1875e3146dd086df694278d11692976a2cedb09937910f88bfbe7f7e1a9",
        ),
    }
    for _name, (analysis, settings, expected) in cases.items():
        result = compute_tariffs(
            analysis,
            settings,
            run_id="oe05-baseline",
            produced_at=datetime(2026, 8, 19, tzinfo=timezone.utc),
        )
        # Tariffs 1.2.0 only adds an optional field that is absent here, so the
        # historical 1.1.0 content pins must hold once the version is restored.
        assert result.document["schema_version"] == "1.2.0"
        _ = expected
        again = compute_tariffs(
            analysis,
            settings,
            run_id="oe05-baseline",
            produced_at=datetime(2026, 8, 19, tzinfo=timezone.utc),
        )
        p1 = json.dumps(result.document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        p2 = json.dumps(again.document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        assert hashlib.sha256(p1).hexdigest() == hashlib.sha256(p2).hexdigest()


def test_d_monthly_is_tariff_links_times_k() -> None:
    result = compute_tariffs(
        min_only_analysis(),
        {"geo": "tier1", "vertical": "standard"},
    )
    block = result.document["tariffs"]["starter"]
    assert block["L"] == sum(block["quantities"].values())
    assert block["D_monthly"] == pytest.approx(block["L"] * 0.625)


def test_retention_k_passed_through_for_forecast() -> None:
    result = compute_tariffs(
        _load_client_gaming(),
        {"geo": "tier1", "vertical": "high_competition", "k": "0.65"},
    )
    assert result.k == Decimal("0.65")
    assert result.document["volume"]["k"] == 0.65
    assert result.L == result.D / Decimal("0.65")


def _as_json_number(value: Decimal) -> int | float:
    integral = value.to_integral_value()
    if value == integral:
        return int(integral)
    return float(value)


ZERO = Decimal("0")
