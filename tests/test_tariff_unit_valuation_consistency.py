"""Valuation and assembly must use the same relative purchasable mix."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import astuple
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal, localcontext
from itertools import permutations

import pytest

from linkscope.modules.tariffs import TariffsInputError, compute_tariffs, min_only_analysis
from linkscope.tariffs.assembly import Geo, Vertical, assemble_basket, price_list
from linkscope.tariffs.provenance import target_input_sha256
from linkscope.tariffs.targets import cost_of_volume, mixed_link_price

CASES = (("tier1", "standard", "USD"), ("tier2", "competitive", "EUR"), ("emerging", "standard", "USD"))
NORMALIZED = {"crowd": Decimal("0.25"), "articles": Decimal("0.5"), "submits": Decimal("0.25")}


def _analysis():
    # G < 0, T_median = 240 / 12 = 20, D = 20, L = 20 / 0.625 = 32.
    return min_only_analysis(client_rd=5000, competitor_rd=4900, growth=240)


def _scaled(factor: str):
    return {key: value * Decimal(factor) for key, value in NORMALIZED.items()}


def _real_oracle(prices):
    # 32 links at a 1:2:1 mix are exactly 8 crowd, 16 articles, 8 submits.
    return 8 * prices["crowd"] + 16 * prices["article"] + 8 * prices["submit"]


@pytest.mark.parametrize("geo,vertical,_currency", CASES)
@pytest.mark.parametrize("factor", ["0.01", "0.4", "1", "100"])
def test_mixed_unit_price_has_an_independent_weighted_mean_oracle(geo, vertical, _currency, factor):
    prices = price_list(geo, vertical)
    shares = {"crowd": Decimal(factor), "article": 2 * Decimal(factor), "submit": Decimal(factor)}
    expected = (prices["crowd"] + 2 * prices["article"] + prices["submit"]) / 4
    assert mixed_link_price(shares, prices) == expected


@pytest.mark.parametrize("precision,rounding", [(6, ROUND_DOWN), (18, ROUND_CEILING), (50, ROUND_DOWN)])
def test_exact_relative_weights_stay_scale_invariant_in_different_decimal_contexts(precision, rounding):
    prices = {"crowd": Decimal("6"), "article": Decimal("270"), "submit": Decimal("2.5")}
    with localcontext() as context:
        context.prec = precision
        context.rounding = rounding
        for factor in (Decimal("0.001"), Decimal("1"), Decimal("1000")):
            assert mixed_link_price(
                {"crowd": factor, "article": 2 * factor, "submit": factor}, prices,
            ) == Decimal("137.125")
        assert (context.prec, context.rounding) == (precision, rounding)


def test_reordered_weights_follow_price_order_at_a_decimal_rounding_boundary():
    prices = price_list("tier1", "standard")
    shares = {
        "crowd": Decimal("0.1234567"),
        "submit": Decimal("0.2345678"),
        "article": Decimal("0.3456789"),
    }
    with localcontext() as context:
        context.prec = 6
        context.rounding = ROUND_CEILING
        for order in permutations(shares):
            reordered = {key: shares[key] for key in order}
            assert mixed_link_price(reordered, prices) == Decimal("126.229")


def test_unpriced_zero_negative_and_nonfinite_entries_cannot_dilute_the_unit_price():
    shares = {
        "crowd": Decimal("0.1"), "submit": Decimal("0.3"),
        "pbn": Decimal("0.6"), "unknown": Decimal("100"),
        "article": Decimal("0"), "catalog": Decimal("-1"),
        "main": Decimal("Infinity"), "bad_weight": Decimal("NaN"),
        "free": Decimal("10"), "negative_price": Decimal("10"),
        "bad_price": Decimal("10"), "infinite_price": Decimal("10"),
    }
    prices = {
        "crowd": Decimal("6"), "submit": Decimal("2.5"),
        "article": Decimal("270"), "catalog": Decimal("6"), "main": Decimal("270"),
        "bad_weight": Decimal("1"), "free": Decimal("0"), "negative_price": Decimal("-1"),
        "bad_price": Decimal("NaN"), "infinite_price": Decimal("Infinity"),
    }
    # Only 0.1 crowd and 0.3 submits are purchasable: (0.6 + 0.75) / 0.4.
    assert mixed_link_price(shares, prices) == Decimal("3.375")


@pytest.mark.parametrize("shares", [{}, {"pbn": Decimal("1")}, {"submit": Decimal("0")}])
def test_no_eligible_mix_returns_zero_without_calling_the_allocator(shares):
    def forbidden_allocator(*_args):
        pytest.fail("an empty eligible mix cannot request a basket")

    assert mixed_link_price(shares, {"submit": Decimal("2.5")}) == 0
    assert cost_of_volume(
        Decimal("32"), Geo.TIER1, Vertical.STANDARD, shares,
        price_list_fn=lambda *_: {"submit": Decimal("2.5")},
        assemble_basket_fn=forbidden_allocator,
    ) == 0


@pytest.mark.parametrize("geo,vertical,_currency", CASES)
def test_cost_of_volume_delegates_the_independent_normalized_budget_to_existing_assembly(geo, vertical, _currency):
    shares = {"crowd": Decimal("0.01"), "article": Decimal("0.02"), "submit": Decimal("0.01"), "pbn": Decimal("0.96")}
    before = deepcopy(shares)
    prices = price_list(geo, vertical)
    budget = _real_oracle(prices)
    expected = assemble_basket(budget, geo, vertical, shares)
    calls = []

    def record_allocator(target, actual_geo, actual_vertical, actual_shares):
        calls.append((target, actual_geo, actual_vertical, actual_shares))
        return assemble_basket(target, actual_geo, actual_vertical, actual_shares)

    actual = cost_of_volume(
        Decimal("32"), geo, vertical, shares,
        price_list_fn=price_list, assemble_basket_fn=record_allocator,
    )
    assert actual == expected.total == budget
    assert expected.n_links == 32
    assert (expected.qty("crowd"), expected.qty("article"), expected.qty("submit")) == (8, 16, 8)
    assert calls == [(budget, geo, vertical, shares)]
    assert calls[0][3] is shares
    assert shares == before


@pytest.mark.parametrize("geo,vertical,currency", CASES)
@pytest.mark.parametrize("factor", ["0.01", "1", "100"])
def test_public_real_and_automatic_budgets_are_invariant_to_weight_scale(geo, vertical, currency, factor):
    settings = {"geo": geo, "vertical": vertical, "currency": currency}
    baseline = compute_tariffs(_analysis(), {**settings, "shares": NORMALIZED})
    scaled_shares = _scaled(factor)
    actual = compute_tariffs(_analysis(), {**settings, "shares": scaled_shares})
    assert actual.D == baseline.D == Decimal("20")
    assert actual.L == baseline.L == Decimal("32")
    assert actual.targets.real == _real_oracle(price_list(geo, vertical))
    assert actual.targets == baseline.targets
    assert actual.tariff_set == baseline.tariff_set
    assert {
        key: Decimal(str(value)) for key, value in actual.document["type_proportions"].items()
    } == scaled_shares


@pytest.mark.parametrize("geo,vertical,currency", CASES)
def test_named_budget_limits_use_the_corrected_independent_real_inclusively(geo, vertical, currency):
    settings = {"geo": geo, "vertical": vertical, "currency": currency, "shares": _scaled("0.04")}
    expected_real = _real_oracle(price_list(geo, vertical))
    floor = Decimal("400") if currency == "EUR" else Decimal("500" if geo == "tier1" else "250")
    for budget in (floor, expected_real):
        result = compute_tariffs(_analysis(), {**settings, "client_budget": budget})
        assert result.targets.minimal == budget
        assert result.targets.real == expected_real
    for budget, message in ((floor - Decimal("0.01"), "below geo floor"), (expected_real + Decimal("0.01"), "above computed benchmark")):
        with pytest.raises(TariffsInputError, match=message):
            compute_tariffs(_analysis(), {**settings, "client_budget": budget})


def test_explicit_targets_and_fixed_budget_baskets_keep_their_identity_and_hash():
    exact = dict(zip(("starter", "standard", "growth", "scale"), map(Decimal, ("500", "1000", "2000", "4000"))))
    before = deepcopy(exact)
    settings = {"geo": "tier1", "vertical": "standard", "tariff_targets": exact, "client_budget": exact["starter"]}
    normalized = compute_tariffs(_analysis(), {**settings, "shares": NORMALIZED})
    partial = compute_tariffs(_analysis(), {**settings, "shares": _scaled("0.04")})
    assert exact == before
    assert dict(partial.targets.by_tier) == exact
    assert partial.tariff_set == normalized.tariff_set
    assert partial.document["target_mapping"] == normalized.document["target_mapping"]
    assert partial.document["target_mapping"]["target_input_sha256"] == target_input_sha256(exact)


def test_client_exclusion_is_applied_before_valuation_normalizes_remaining_weights():
    settings = {"geo": "tier1", "vertical": "standard", "shares": _scaled("0.04"), "excluded_link_types": ["articles"]}
    result = compute_tariffs(_analysis(), settings)
    # Articles are excluded; 32 links split equally between crowd ($10) and submits ($5).
    # The established floor guard lifts 16*10 + 16*5 = 240 to 500.
    assert result.targets.real == Decimal("500")
    assert "article" not in result.shares
    assert mixed_link_price(result.shares, price_list("tier1", "standard")) == Decimal("7.5")


@pytest.mark.parametrize("geo,vertical,currency", CASES)
def test_missing_article_query_keeps_requested_article_weight_in_money_targets(geo, vertical, currency):
    settings = {"geo": geo, "vertical": vertical, "currency": currency, "shares": _scaled("0.04")}
    available = compute_tariffs(_analysis(), settings, article_query_available=True)
    withheld = compute_tariffs(_analysis(), settings, article_query_available=False)
    assert withheld.targets == available.targets
    assert withheld.targets.real == _real_oracle(price_list(geo, vertical))
    assert "article" not in withheld.shares
    assert all(basket.qty("article") == 0 for basket in withheld.tariff_set.tariffs.values())
    assert Decimal(str(withheld.document["purchase_adjustments"][0]["withheld_share"])) == Decimal("0.02")
