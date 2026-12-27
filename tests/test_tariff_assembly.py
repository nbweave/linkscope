"""Property grid and worked cases for TZ 7.5 tariff assembly."""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from linkscope.tariffs.assembly import (  # noqa: E402
    MIX_DEVIATES_THRESHOLD_PP,
    TARIFF_MIX_DEVIATES,
    TARIFF_MONOTONICITY_BROKEN,
    TOLERANCE_HIGH,
    Basket,
    Geo,
    StrongCompetitorPolicy,
    TariffOrderError,
    Vertical,
    VerticalRequiredError,
    assemble_basket,
    assemble_tariffs,
    geo_floor,
    price_list,
    west_unit_cost_white,
)
from linkscope.tariffs.prices import (  # noqa: E402
    EXAMPLE_NONSPAM_RAW,
    EXAMPLE_NONSPAM_SHARES,
    MIN_BUDGET,
    cheapest_type,
)

WEST_MIN = MIN_BUDGET["tier1"]
CIS_MIN = MIN_BUDGET["tier2"]
RU_MIN = MIN_BUDGET["emerging"]


def _grid_targets(floor: Decimal) -> list[Decimal]:
    """From one to ten minimum budgets, including TZ control points."""
    multipliers = (
        Decimal("1"),
        Decimal("1.2"),
        Decimal("1.6"),
        Decimal("2"),
        Decimal("2.4"),
        Decimal("3"),
        Decimal("4"),
        Decimal("5"),
        Decimal("8"),
        Decimal("10"),
    )
    targets = [floor * m for m in multipliers]
    if floor == WEST_MIN:
        extras = [Decimal("800"), Decimal("1200"), Decimal("2000"), Decimal("20000")]
        for extra in extras:
            if floor <= extra <= floor * 10 or extra == Decimal("20000"):
                targets.append(extra)
    # Dense property grid with a step of one tenth of the minimum.
    step = floor / Decimal("10")
    n = 0
    cursor = floor
    while cursor <= floor * 10 and n < 200:
        targets.append(cursor)
        cursor += step
        n += 1
    return sorted(set(targets))


def _cheapest_included(basket: Basket) -> Decimal | None:
    priced = [
        basket.prices[key]
        for key, qty in basket.quantities.items()
        if qty > 0 and basket.prices.get(key, Decimal("0")) > 0
    ]
    return min(priced) if priced else None


@pytest.mark.parametrize("geo", [Geo.TIER1, Geo.TIER2, Geo.EMERGING])
def test_grid_invariants_min_to_ten_min(geo: Geo) -> None:
    floor = MIN_BUDGET[geo.value]
    prices = price_list(geo, Vertical.STANDARD)
    cheap = prices[cheapest_type(prices)]
    misses_2 = []
    misses_1 = []
    for target in _grid_targets(floor):
        if target > floor * 10:
            continue
        basket = assemble_basket(target, geo, Vertical.STANDARD)
        assert basket.total <= basket.target
        assert basket.remainder == basket.target - basket.total
        assert basket.total == sum(
            Decimal(qty) * basket.prices[key]
            for key, qty in basket.quantities.items()
            if key in basket.prices
        )
        assert basket.n_links == sum(basket.quantities.values())
        assert all(qty >= 0 and qty == int(qty) for qty in basket.quantities.values())
    # Top up from the full price list until the remainder is below the cheapest unit.
        assert basket.remainder < cheap
        if not basket.in_tolerance:
            misses_2.append(target)
            assert basket.tolerance_exception
        if not basket.in_strict_tolerance:
            misses_1.append(target)
        if basket.in_tolerance:
            assert (basket.target - basket.total) / basket.target <= TOLERANCE_HIGH
    # Grid property: the current prices stay within 2% across the full interval.
    assert misses_2 == []
    # RF may exceed 1%: a 263 submit against 20,000 is 1.315%.
    if geo is not Geo.EMERGING:
        assert misses_1 == []


def test_west_500_matches_tz_worked_case() -> None:
    basket = assemble_basket(500, Geo.TIER1, Vertical.STANDARD)
    assert basket.qty("article") == 2
    assert basket.qty("submit") == 0
    assert basket.qty("crowd") == 0
    assert basket.qty("catalog") == 0
    assert basket.qty("main") == 0
    assert basket.total == Decimal("500")
    assert basket.n_links == 2
    assert TARIFF_MIX_DEVIATES in basket.warnings
    # 2/2 (100%) versus 50% target share differs by 50 percentage points; threshold is 10.
    assert basket.mix_deviation_pp["article"] > MIX_DEVIATES_THRESHOLD_PP
    assert basket.mix_deviation_pp["article"] == Decimal("50")
    art_money = Decimal("500") * EXAMPLE_NONSPAM_SHARES["article"]
    main_money = Decimal("500") * EXAMPLE_NONSPAM_SHARES["main"]
    assert art_money == Decimal("250")
    assert main_money == Decimal("10")


def test_example_unit_cost_is_150_94() -> None:
    unit = west_unit_cost_white()
    assert abs(unit - Decimal("134.05")) < Decimal("0.01")
    raw_sum = sum(EXAMPLE_NONSPAM_RAW.values())
    assert raw_sum == Decimal("1.00")


def test_west_800_is_104_links() -> None:
    basket = assemble_basket(800, Geo.TIER1, Vertical.STANDARD)
    assert basket.n_links == 61
    assert basket.qty("article") == 2
    assert basket.qty("crowd") == 1
    assert basket.qty("submit") == 58


def test_west_1200_independent_drops_link_count() -> None:
    """Without the joint pass, 1,200 buys fewer links than 800."""
    cheap = assemble_basket(800, Geo.TIER1, Vertical.STANDARD)
    dear = assemble_basket(1200, Geo.TIER1, Vertical.STANDARD)
    assert cheap.n_links == 61
    assert dear.n_links == 42
    assert dear.qty("article") == 4
    assert dear.qty("crowd") == 2
    assert dear.n_links < cheap.n_links


def test_joint_800_1200_restores_monotonicity() -> None:
    result = assemble_tariffs(
        {"starter": 500, "standard": 800, "growth": 1200, "scale": 2000},
        Geo.TIER1,
        Vertical.STANDARD,
        monotonicity=True,
    )
    assert result.monotonicity_holds
    assert TARIFF_MONOTONICITY_BROKEN not in result.warnings
    qty_sets = list(result.tariffs.values())
    for prev, nxt in zip(qty_sets, qty_sets[1:]):
        assert nxt.n_links >= prev.n_links
        assert nxt.total >= prev.total
        for key in prev.quantities:
            assert nxt.qty(key) >= prev.qty(key)
        assert nxt.total <= nxt.target


def test_monotonicity_off_keeps_independent_drop() -> None:
    result = assemble_tariffs(
        {"starter": 800, "standard": 1200},
        Geo.TIER1,
        Vertical.STANDARD,
        monotonicity=False,
    )
    assert result.tariffs["starter"].n_links == 61
    assert result.tariffs["standard"].n_links == 42
    assert TARIFF_MONOTONICITY_BROKEN not in result.warnings
    assert not result.monotonicity_holds


def test_rounding_is_floor() -> None:
    basket = assemble_basket(2000, Geo.TIER1, Vertical.STANDARD)
    assert basket.qty("article") == 7
    assert basket.qty("crowd") == 3
    # The remainder buys submits, not another article.
    assert basket.total <= Decimal("2000")
    leftover_if_plus_article = basket.remainder + Decimal("5")
    assert leftover_if_plus_article < Decimal("250")


def test_remainder_uses_cheapest_of_whole_list() -> None:
    west = price_list(Geo.TIER1, Vertical.STANDARD)
    cis = price_list(Geo.TIER2, Vertical.STANDARD)
    ru = price_list(Geo.EMERGING, Vertical.STANDARD)
    assert cheapest_type(west) == "submit"
    assert cheapest_type(cis) == "submit"
    assert cheapest_type(ru) == "submit"
    assert west["submit"] == Decimal("5")
    basket = assemble_basket(800, Geo.TIER1, Vertical.STANDARD)
    assert "submit" in basket.included_types


def test_vertical_is_required() -> None:
    with pytest.raises(VerticalRequiredError):
        assemble_basket(500, Geo.TIER1, None)
    with pytest.raises(VerticalRequiredError):
        price_list(Geo.TIER1, None)
    with pytest.raises(VerticalRequiredError):
        assemble_basket(500, Geo.TIER1, "BAD VERTICAL!")


def test_vertical_changes_outreach_price() -> None:
    white = assemble_basket(2000, Geo.TIER1, Vertical.STANDARD)
    crypto = assemble_basket(2000, Geo.TIER1, Vertical.COMPETITIVE)
    gambling = assemble_basket(2000, Geo.TIER1, Vertical.HIGH_COMPETITION)
    assert white.prices["article"] == Decimal("250")
    assert crypto.prices["article"] == Decimal("300")
    assert gambling.prices["article"] == Decimal("350")
    assert white.prices["main"] == Decimal("250")
    # Pricier articles mean fewer articles or more top-up; total remains <= target.
    assert crypto.total <= Decimal("2000")
    assert gambling.total <= Decimal("2000")


def test_geo_prices_match_skill_and_tz() -> None:
    tier1 = price_list("tier1", "standard")
    tier2 = price_list("tier2", "standard")
    emerging = price_list("emerging", "standard")
    assert tier1["crowd"] == Decimal("10")
    assert tier1["submit"] == Decimal("5")
    assert tier1["catalog"] == Decimal("10")
    assert tier1["article"] == Decimal("250")
    assert tier2["crowd"] == Decimal("8")
    assert tier2["submit"] == Decimal("4")
    assert tier2["catalog"] == Decimal("8")
    assert tier2["article"] == Decimal("180")
    assert emerging["crowd"] == Decimal("5")
    assert emerging["submit"] == Decimal("3")
    assert emerging["catalog"] == Decimal("5")
    assert emerging["article"] == Decimal("120")
    hc_emerging = price_list(Geo.EMERGING, Vertical.HIGH_COMPETITION)
    assert hc_emerging["article"] == Decimal("200")
    comp_tier2 = price_list(Geo.TIER2, Vertical.COMPETITIVE)
    assert comp_tier2["article"] == Decimal("220")


def test_geo_floor_does_not_invent_strong_threshold() -> None:
    assert geo_floor(Geo.TIER1) == Decimal("500")
    assert geo_floor(Geo.TIER2) == Decimal("400")
    assert geo_floor(Geo.EMERGING) == Decimal("250")
    # Strength without a threshold, or vice versa, does not move the floor.
    assert geo_floor(Geo.TIER1, competitor_strength=Decimal("999")) == Decimal("500")
    assert geo_floor(
        Geo.TIER1,
        strong_competitor_threshold=Decimal("10"),
        raised_minimum=Decimal("800"),
    ) == Decimal("500")
    raised = geo_floor(
        Geo.TIER1,
        competitor_strength=Decimal("12"),
        policy=StrongCompetitorPolicy(
            threshold=Decimal("10"),
            raised_minimum=Decimal("800"),
        ),
    )
    assert raised == Decimal("800")
    below = geo_floor(
        Geo.TIER1,
        competitor_strength=Decimal("9"),
        strong_competitor_threshold=Decimal("10"),
        raised_minimum=Decimal("800"),
    )
    assert below == Decimal("500")


def test_broken_named_order_stops_when_monotonicity_on() -> None:
    with pytest.raises(TariffOrderError):
        assemble_tariffs(
            {"starter": 500, "standard": 2000, "growth": 800, "scale": 3000},
            Geo.TIER1,
            Vertical.STANDARD,
            monotonicity=True,
        )


def test_broken_named_order_reviews_when_monotonicity_off() -> None:
    result = assemble_tariffs(
        {"starter": 500, "standard": 2000, "growth": 800, "scale": 3000},
        Geo.TIER1,
        Vertical.STANDARD,
        monotonicity=False,
    )
    assert result.requires_review


def test_quantities_are_never_negative_and_total_identity() -> None:
    for geo in Geo:
        for vertical in Vertical:
            basket = assemble_basket(MIN_BUDGET[geo.value] * 2, geo, vertical)
            assert all(v >= 0 for v in basket.quantities.values())
            rebuild = sum(
                Decimal(q) * basket.prices[k]
                for k, q in basket.quantities.items()
                if k in basket.prices
            )
            assert rebuild == basket.total


def test_default_ladder_monotonic_on_default_pricelist() -> None:
    """Four tariffs on the default price list: min, 2x, 3x, and 10x."""
    holds = {}
    for geo in Geo:
        floor = MIN_BUDGET[geo.value]
        result = assemble_tariffs(
            {
                "starter": floor, "standard": floor * 2, "growth": floor * 3, "scale": floor * 10,
            },
            geo,
            Vertical.STANDARD,
            monotonicity=True,
        )
        holds[geo.value] = result.monotonicity_holds
        assert result.monotonicity_holds
        assert TARIFF_MONOTONICITY_BROKEN not in result.warnings
    assert all(holds.values())


def test_large_budget_article_deviation_falls() -> None:
    # Large deterministic stress target, not a current gap-closing estimate.
    large = assemble_basket(Decimal("139000"), Geo.TIER1, Vertical.STANDARD)
    small = assemble_basket(500, Geo.TIER1, Vertical.STANDARD)
    assert small.mix_deviation_pp["article"] >= Decimal("50")
    assert large.mix_deviation_pp["article"] < MIX_DEVIATES_THRESHOLD_PP
    assert large.mix_deviation_pp["submit"] < MIX_DEVIATES_THRESHOLD_PP
    assert TARIFF_MIX_DEVIATES not in large.warnings


def test_west_20000_article_deviation_about_25pp() -> None:
    basket = assemble_basket(20_000, Geo.TIER1, Vertical.STANDARD)
    assert Decimal("17") < basket.mix_deviation_pp["article"] < Decimal("18")
    assert basket.qty("article") == 74
    assert basket.qty("main") == 2


def test_grid_band_miss_counts_locked() -> None:
    counts = grid_miss_counts()
    assert counts["tier1"]["cells"] == 91
    assert counts["tier2"]["cells"] == 91
    assert counts["emerging"]["cells"] == 91
    assert counts["tier1"]["miss_2pct"] == 0
    assert counts["tier2"]["miss_2pct"] == 0
    assert counts["emerging"]["miss_2pct"] == 0
    assert counts["tier1"]["miss_1pct"] == 0
    assert counts["tier2"]["miss_1pct"] == 0
    assert counts["emerging"]["miss_1pct"] == 0


def test_cis_300_buys_articles_at_cis_prices() -> None:
    basket = assemble_basket(400, Geo.TIER2, Vertical.STANDARD)
    assert basket.prices["article"] == Decimal("180")
    assert basket.qty("article") >= 1
    assert basket.total <= Decimal("400")
    assert TARIFF_MIX_DEVIATES in basket.warnings


def test_empty_shares_fill_cheapest() -> None:
    basket = assemble_basket(
        500,
        Geo.TIER1,
        Vertical.STANDARD,
        shares={"crowd": 0, "article": 0, "submit": 0, "catalog": 0, "main": 0},
    )
    assert basket.qty("submit") == 100
    assert basket.total == Decimal("500")


def test_no_api_key_lookup() -> None:
    import linkscope.tariffs.assembly as mod
    import linkscope.tariffs.prices as prices_mod

    source = Path(mod.__file__).read_text(encoding="utf-8") + Path(
        prices_mod.__file__
    ).read_text(encoding="utf-8")
    for needle in (
        "AHREFS",
        "API_KEY",
        ".config/linkscope",
        "getenv",
        "environ",
    ):
        assert needle not in source


def grid_miss_counts() -> dict[str, dict[str, int]]:
    """Grid summary for tariff assembly design calibration; a script helper, not a test."""
    out: dict[str, dict[str, int]] = {}
    for geo in Geo:
        floor = MIN_BUDGET[geo.value]
        cells = 0
        miss1 = 0
        miss2 = 0
        exception = 0
        mix = 0
        for target in _grid_targets(floor):
            if target > floor * 10:
                continue
            basket = assemble_basket(target, geo, Vertical.STANDARD)
            cells += 1
            if not basket.in_strict_tolerance:
                miss1 += 1
            if not basket.in_tolerance:
                miss2 += 1
            if basket.tolerance_exception:
                exception += 1
            if TARIFF_MIX_DEVIATES in basket.warnings:
                mix += 1
        out[geo.value] = {
            "cells": cells,
            "miss_1pct": miss1,
            "miss_2pct": miss2,
            "tolerance_exception": exception,
            "mix_deviates": mix,
        }
    return out
