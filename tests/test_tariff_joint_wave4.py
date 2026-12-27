"""Public joint-tariff contracts, characterized before the wave-4 rewrite."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal, InvalidOperation

import pytest

from linkscope.tariffs import assemble_tariffs
from linkscope.tariffs.assembly import TariffOrderError, VerticalRequiredError


@pytest.mark.parametrize("geo,currency", [("tier1", "USD"), ("tier2", "EUR"), ("emerging", "USD")])
def test_empty_joint_result_has_no_inherited_state(geo, currency):
    result = assemble_tariffs({}, geo, "standard")
    assert asdict(result) == {
        "tariffs": {},
        "warnings": (),
        "requires_review": False,
        "monotonicity_enabled": True,
        "monotonicity_holds": True,
        "currency": currency,
        "geo": geo,
        "vertical": "standard",
    }
    assert list(asdict(result)) == [
        "tariffs", "warnings", "requires_review", "monotonicity_enabled",
        "monotonicity_holds", "currency", "geo", "vertical",
    ]


def test_alias_collisions_use_last_amount_but_publish_canonical_names():
    targets = {
        " scale ": "20", "growth": "15", "STARTER": "50",
        "standard": "10", "starter": "5",
    }
    before = deepcopy(targets)
    result = assemble_tariffs(targets, "tier1", "standard", shares={})
    assert targets == before
    assert list(result.tariffs) == ["starter", "standard", "growth", "scale"]
    assert [b.target for b in result.tariffs.values()] == [
        Decimal("5"), Decimal("10"), Decimal("15"), Decimal("20"),
    ]
    assert [b.qty("submit") for b in result.tariffs.values()] == [1, 2, 3, 4]
    assert result.warnings == ("TARIFF_MIX_DEVIATES",)
    assert result.requires_review is False
    assert result.monotonicity_holds is True


@pytest.mark.parametrize(
    "targets,geo,vertical,shares,mix,error,message",
    [
        ({"unknown": "bad"}, "bad", None, {"article": "bad"}, "bad",
         ValueError, "unknown geo: 'bad'"),
        ({"unknown": "bad"}, "tier1", None, {"article": "bad"}, "bad",
         VerticalRequiredError,
         "vertical is required (standard, competitive, high_competition, or a custom lowercase slug)"),
        ({"unknown": 1}, "tier1", "standard", {"article": "bad"}, 10,
         InvalidOperation, "[<class 'decimal.ConversionSyntax'>]"),
        ({"unknown": 1}, "tier1", "standard", {}, "bad",
         InvalidOperation, "[<class 'decimal.ConversionSyntax'>]"),
        # Assignment evaluates the money RHS before the tariff-name subscript.
        ({"unknown": "bad"}, "tier1", "standard", {}, 10,
         InvalidOperation, "[<class 'decimal.ConversionSyntax'>]"),
        ({"starter": 0, "standard": -1}, "tier1", "standard", {}, 10,
         TariffOrderError,
         "named tariff sums decrease; monotonicity is on, refusing to silently reorder"),
        ({"starter": -1}, "tier1", "standard", {}, 10,
         RuntimeError, "basket total 0 exceeds target -1"),
    ],
)
def test_joint_admission_preserves_exception_type_text_and_precedence(
    targets, geo, vertical, shares, mix, error, message,
):
    with pytest.raises(error) as caught:
        assemble_tariffs(targets, geo, vertical, shares, mix_threshold_pp=mix)
    assert type(caught.value) is error
    assert str(caught.value) == message


@pytest.mark.parametrize(
    "amount,quantity,total",
    [("0", 0, "0"), ("0.01", 0, "0"), ("4.99", 0, "0"),
     ("5", 1, "5"), ("5.01", 1, "5"), ("10", 2, "10")],
)
def test_joint_smallest_unit_boundary_is_literal(amount, quantity, total):
    result = assemble_tariffs({"starter": amount}, "tier1", "standard", shares={})
    basket = result.tariffs["starter"]
    assert basket.quantities == {
        "crowd": 0, "article": 0, "submit": quantity, "main": 0, "pbn": 0, "catalog": 0,
    }
    assert list(basket.quantities) == ["crowd", "article", "submit", "main", "pbn", "catalog"]
    assert basket.total == Decimal(total)
    assert basket.remainder == Decimal(amount) - Decimal(total)


def test_disabled_monotonicity_distinguishes_name_order_from_quantity_order():
    ordered = assemble_tariffs(
        {"standard": 1200, "starter": 800}, "tier1", "standard", monotonicity=False,
    )
    assert list(ordered.tariffs) == ["starter", "standard"]
    assert [b.n_links for b in ordered.tariffs.values()] == [61, 42]
    assert ordered.monotonicity_holds is False
    assert ordered.requires_review is False
    assert ordered.warnings == ("TARIFF_MIX_DEVIATES",)
    decreasing = assemble_tariffs(
        {"standard": 10, "starter": 20}, "tier1", "standard", {}, monotonicity=False,
    )
    assert list(decreasing.tariffs) == ["starter", "standard"]
    assert [b.qty("submit") for b in decreasing.tariffs.values()] == [4, 2]
    assert decreasing.monotonicity_holds is False
    assert decreasing.requires_review is True
    assert decreasing.warnings == ("TARIFF_MIX_DEVIATES",)


def test_joint_lift_keeps_the_immediate_predecessor_and_budget():
    result = assemble_tariffs(
        {"scale": 2000, "growth": 1200, "standard": 800, "starter": 500}, "tier1", "standard",
    )
    baskets = list(result.tariffs.values())
    assert baskets[0].quantities == {
        "crowd": 0, "article": 2, "submit": 0, "main": 0, "pbn": 0, "catalog": 0,
    }
    for earlier, later in zip(baskets, baskets[1:]):
        assert later.total <= later.target
        assert later.total >= earlier.total
        assert all(later.qty(key) >= qty for key, qty in earlier.quantities.items())
    assert result.monotonicity_holds is True
    assert result.warnings == ("TARIFF_MIX_DEVIATES",)


def test_joint_inputs_and_returned_evidence_are_not_shared_across_calls():
    targets = {"starter": 500, "standard": 800}
    shares = {"article": Decimal("3"), "submit": Decimal("1")}
    before = deepcopy((targets, shares))
    result = assemble_tariffs(targets, "tier1", "standard", shares)
    assert (targets, shares) == before
    original = deepcopy(result.tariffs["standard"].target_shares)
    result.tariffs["starter"].target_shares["article"] = Decimal("99")
    result.tariffs["starter"].quantities["submit"] = 999999
    assert result.tariffs["standard"].target_shares == original
    fresh = assemble_tariffs({"starter": 5}, "tier1", "standard", {})
    assert fresh.tariffs["starter"].qty("submit") == 1
    assert fresh.tariffs["starter"].target_shares == {}
