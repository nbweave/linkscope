# -*- coding: utf-8 -*-
"""The capped alternative redistributes the money it frees, or says why it cannot.

Table driven over the two documented target grids and the boundary cases: a cap
that does not bind, freed money with no receiver, a single eligible type and an
indivisible remainder. Authored here; runtime status recorded by the local gate.
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import pytest

from linkscope.tariffs.submit_cap import (
    DEFAULT_SUBMIT_CAP,
    build_capped_option,
    receiver_weights,
    redistribute,
)

PRICES = {
    "crowd": 315,
    "articles": 4000,
    "submits": 263,
    "regional_directory": 315,
    "homepage": 4000,
    "pbn": None,
}
TYPES = ("crowd", "articles", "submits", "homepage", "pbn", "regional_directory")
TARIFF_IDS = ("starter", "standard", "growth", "scale")
# The weights this dataset really carries: only crowd and submits survive the
# non-spam filter, so nothing else may ever receive the freed money.
RTE_WEIGHTS = {"crowd": 0.007407407407407408, "submits": 0.04188337273443656}


def _document(baskets, targets, weights=RTE_WEIGHTS, prices=None):
    """One tariffs.json shape: quantities per tier plus their exact saved totals."""
    unit_prices = dict(PRICES if prices is None else prices)
    blocks = {}
    for tariff_id, basket, target in zip(TARIFF_IDS, baskets, targets):
        quantities = {key: 0 for key in TYPES}
        quantities.update(basket)
        total = sum(unit_prices[key] * count for key, count in quantities.items() if count)
        blocks[tariff_id] = {
            "target_amount": target,
            "quantities": quantities,
            "total": total,
        }
    return {
        "tariffs": blocks,
        "price_list": {"currency": "EUR", "unit_prices": unit_prices},
        "type_proportions": dict(weights),
    }


DEMONSTRATION = _document(
    [
        {"crowd": 10, "submits": 64},
        {"crowd": 22, "submits": 125},
        {"crowd": 33, "submits": 188},
        {"crowd": 44, "submits": 251},
    ],
    (20000, 40000, 60000, 80000),
)
# TZ 7.1 names this grid, so the alternative has to work on it as well.
DOCUMENTED = _document(
    [
        {"crowd": 55, "submits": 314},
        {"crowd": 138, "submits": 785},
        {"crowd": 221, "submits": 1256},
        {"crowd": 443, "submits": 2511},
    ],
    (100000, 250000, 400000, 800000),
)


def _options(document):
    return {tariff_id: build_capped_option(document, tariff_id) for tariff_id in TARIFF_IDS}


def _assert_sound(option, document):
    """Invariants every alternative must keep, whatever the dataset."""
    variant, original = option["variant"], option["original"]
    target = option["target_amount"]
    weights = receiver_weights(document, document["price_list"]["unit_prices"])
    assert variant["total"] <= target
    assert variant["quantities"]["submits"] <= DEFAULT_SUBMIT_CAP
    for key in TYPES:
        assert isinstance(variant["quantities"][key], int)
        if key not in weights:
            assert variant["quantities"][key] == original["quantities"][key]
        assert variant["quantities"][key] >= 0
    if option["cap_binding"]:
        room = target - option["capped"]["total"]
        assert variant["redistributed_amount"] + variant["remainder_amount"] == room
    else:
        assert variant["quantities"] == original["quantities"]
        assert variant["redistributed_amount"] == 0
    assert variant["unspent_to_target"] == target - variant["total"]


@pytest.mark.parametrize("document", [DEMONSTRATION, DOCUMENTED])
def test_every_tier_of_both_documented_grids_stays_sound(document):
    before = deepcopy(document)
    for option in _options(document).values():
        _assert_sound(option, document)
    assert document == before


def test_demonstration_grid_moves_the_freed_money_into_crowd_only():
    options = _options(DEMONSTRATION)
    for tariff_id in ("starter", "standard", "growth"):
        assert options[tariff_id]["cap_binding"] is False
        assert options[tariff_id]["variant"]["redistributed_amount"] == 0
    real = options["scale"]
    assert real["cap_binding"] is True
    assert real["original"]["quantities"]["crowd"] == 44
    assert real["variant"]["quantities"] == {
        "crowd": 86, "articles": 0, "submits": 200,
        "homepage": 0, "pbn": 0, "regional_directory": 0,
    }
    assert real["original"]["total"] == 79873
    assert real["variant"]["total"] == 79690
    assert real["freed_amount"] == 13413
    assert real["variant"]["redistributed_amount"] == 13230
    assert real["variant"]["remainder_amount"] == 310
    assert real["variant"]["receivers"] == ["crowd", "submits"]


def test_documented_grid_spends_every_tier_without_passing_its_target():
    options = _options(DOCUMENTED)
    crowd = [options[tariff_id]["variant"]["quantities"]["crowd"] for tariff_id in TARIFF_IDS]
    totals = [options[tariff_id]["variant"]["total"] for tariff_id in TARIFF_IDS]
    remainders = [
        options[tariff_id]["variant"]["remainder_amount"] for tariff_id in TARIFF_IDS
    ]
    assert crowd == [150, 626, 1102, 2372]
    assert totals == [99850, 249790, 399730, 799780]
    assert remainders == [150, 210, 270, 220]
    for tariff_id in TARIFF_IDS:
        assert options[tariff_id]["cap_binding"] is True
        assert options[tariff_id]["variant"]["quantities"]["submits"] == DEFAULT_SUBMIT_CAP
    assert crowd == sorted(crowd)
    assert totals == sorted(totals)
    # Every remainder is smaller than one crowd link, the only receiver's price.
    assert all(value < PRICES["crowd"] for value in remainders)


def test_a_cap_that_does_not_bind_leaves_the_tier_exactly_as_it_was():
    option = build_capped_option(DEMONSTRATION, "starter")
    assert option["cap_binding"] is False
    assert option["freed_amount"] == 0
    assert option["variant"]["quantities"] == option["original"]["quantities"]
    assert option["variant"]["total"] == option["original"]["total"] == 19982
    assert option["variant"]["remainder_amount"] == 0
    assert option["variant"]["receivers"] == []


def test_freed_money_with_no_evidenced_receiver_is_reported_not_spent():
    # Submits are the only type with evidence, and they are already at the cap.
    document = _document(
        [{"submits": 76}, {"submits": 152}, {"submits": 228}, {"submits": 304}],
        (20000, 40000, 60000, 80000),
        weights={"submits": 0.0419},
    )
    option = build_capped_option(document, "scale")
    assert option["cap_binding"] is True
    assert option["freed_amount"] == 104 * 263
    assert option["variant"]["quantities"] == option["capped"]["quantities"]
    assert option["variant"]["redistributed_amount"] == 0
    # 80000 - 200 * 263 = 27400 cannot buy a unit of any type with evidence.
    assert option["variant"]["remainder_amount"] == 27400
    assert option["variant"]["unspent_to_target"] == 27400


def test_an_unpriced_evidenced_type_cannot_receive_anything():
    document = _document(
        [{"submits": 76}, {"submits": 152}, {"submits": 228}, {"submits": 304}],
        (20000, 40000, 60000, 80000),
        weights={"submits": 0.0419, "pbn": 0.2},
    )
    option = build_capped_option(document, "scale")
    assert option["variant"]["quantities"]["pbn"] == 0
    assert option["variant"]["remainder_amount"] == 27400


def test_one_eligible_type_takes_the_whole_room_in_whole_units():
    document = _document(
        [{"crowd": 1, "submits": 76}, {"crowd": 1, "submits": 152},
         {"crowd": 1, "submits": 228}, {"crowd": 1, "submits": 304}],
        (20000, 40000, 60000, 80000),
        weights={"crowd": 0.01},
    )
    option = build_capped_option(document, "scale")
    # Room 80000 - 315 - 52600 = 27085; 27085 = 85 * 315 + 310.
    assert option["variant"]["quantities"]["crowd"] == 1 + 85
    assert option["variant"]["redistributed_amount"] == 85 * 315
    assert option["variant"]["remainder_amount"] == 310
    assert option["variant"]["total"] == 80000 - 310


@pytest.mark.parametrize(
    "target,expected_units,expected_remainder",
    [(52600 + 315 * 4, 4, 0), (52600 + 315 * 4 + 1, 4, 1), (52600 + 315 * 5 - 1, 4, 314)],
)
def test_the_indivisible_part_of_the_room_is_reported_as_a_remainder(
    target, expected_units, expected_remainder
):
    document = _document(
        [{"submits": 76}, {"submits": 152}, {"submits": 228}, {"submits": 304}],
        (20000, 40000, 60000, target),
        weights={"crowd": 0.01, "submits": 0.0419},
    )
    option = build_capped_option(document, "scale")
    assert option["variant"]["quantities"]["crowd"] == expected_units
    assert option["variant"]["remainder_amount"] == expected_remainder
    assert option["variant"]["total"] + expected_remainder == target


def test_two_receivers_split_by_weight_and_then_take_the_cheapest_unit_left():
    """Pin the documented rule: proportional floor first, cheapest top-up second."""
    quantities = {key: 0 for key in TYPES}
    quantities["submits"] = DEFAULT_SUBMIT_CAP
    prices = {key: None if value is None else Decimal(value) for key, value in PRICES.items()}
    weights = {"crowd": Decimal("0.01"), "articles": Decimal("0.03")}
    filled, spent, remainder = redistribute(
        quantities, prices, weights, Decimal(10000), DEFAULT_SUBMIT_CAP
    )
    # 2500 of room buys 7 crowd, 7500 buys 1 article, the 3795 left buys 12 crowd.
    assert filled["crowd"] == 19
    assert filled["articles"] == 1
    assert spent == 19 * 315 + 4000
    assert remainder == 15
    assert spent + remainder == 10000


def test_redistribution_is_deterministic_and_never_mutates_its_input():
    quantities = {key: 0 for key in TYPES}
    quantities["submits"] = 150
    prices = {key: None if value is None else Decimal(value) for key, value in PRICES.items()}
    weights = {"crowd": Decimal("0.01"), "submits": Decimal("0.04")}
    first = redistribute(quantities, prices, weights, Decimal(20000), DEFAULT_SUBMIT_CAP)
    second = redistribute(quantities, prices, weights, Decimal(20000), DEFAULT_SUBMIT_CAP)
    assert first == second
    assert quantities["submits"] == 150
    # The capped type may be topped up to the cap and never past it.
    assert first[0]["submits"] == DEFAULT_SUBMIT_CAP
    assert first[1] + first[2] == 20000


def test_the_remainder_and_the_unspent_amount_diverge_when_nothing_can_be_moved():
    """The two money rows are equal only while money is actually redistributed."""
    document = _document(
        [{"submits": 76}, {"submits": 152}, {"submits": 228}, {"submits": 400}],
        (20000, 40000, 60000, 20000),
    )
    option = build_capped_option(document, "scale")
    assert option["cap_binding"] is True
    # The capped basket alone already costs 52600 against a 20000 target.
    assert option["capped"]["total"] == 52600
    assert option["variant"]["remainder_amount"] == 0
    assert option["variant"]["unspent_to_target"] == -32600
    assert option["variant"]["received"] == {}


def test_an_unknown_target_keeps_the_unspent_amount_unknown_and_the_remainder_zero():
    document = _document(
        [{"submits": 76}, {"submits": 152}, {"submits": 228}, {"submits": 304}],
        (20000, 40000, 60000, 80000),
    )
    del document["tariffs"]["scale"]["target_amount"]
    option = build_capped_option(document, "scale")
    assert option["target_amount"] is None
    assert option["variant"]["unspent_to_target"] is None
    assert option["variant"]["remainder_amount"] == 0
    assert option["variant"]["received"] == {}


def test_each_receiver_reports_the_units_and_the_money_it_took():
    assert build_capped_option(DEMONSTRATION, "scale")["variant"]["received"] == {
        "crowd": {"units": 42, "amount": 13230}
    }
    documented = {
        tariff_id: build_capped_option(DOCUMENTED, tariff_id)["variant"]["received"]
        for tariff_id in TARIFF_IDS
    }
    assert documented == {
        "starter": {"crowd": {"units": 95, "amount": 29925}},
        "standard": {"crowd": {"units": 488, "amount": 153720}},
        "growth": {"crowd": {"units": 881, "amount": 277515}},
        "scale": {"crowd": {"units": 1929, "amount": 607635}},
    }
    for tariff_id, received in documented.items():
        option = build_capped_option(DOCUMENTED, tariff_id)
        assert sum(item["amount"] for item in received.values()) == (
            option["variant"]["redistributed_amount"]
        )
