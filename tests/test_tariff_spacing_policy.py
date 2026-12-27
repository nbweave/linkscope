"""Owner-authorized geometric spacing of automatic tariff proposals."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import astuple
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, Context, Decimal, Inexact, getcontext, localcontext
from types import SimpleNamespace

import pytest

from linkscope.modules.tariffs import compute_tariffs, min_only_analysis
from linkscope.tariffs.assembly import Geo, Vertical, assemble_basket, assemble_tariffs, price_list
from linkscope.tariffs.models import TariffsInputError, Volume
from linkscope.tariffs.provenance import target_input_sha256
from linkscope.tariffs.targets import money_targets


def _targets(
    real: Decimal,
    *,
    floor: Decimal = Decimal("500"),
    budget: Decimal | None = None,
    exact: dict[str, Decimal] | None = None,
    demand: Decimal = Decimal("1"),
):
    volume = Volume(
        T_median=demand, T_max=demand, G=Decimal("0"),
        G_basis="referring_domains_non_spam", N=12, N_requested=12,
        D=demand, k=Decimal("0.625"), L=Decimal("1"),
        nature_cap_applied=False, horizon_unreachable=False,
        actual_horizon=None, client_rd=Decimal("1000"), n_competitors=3,
    )
    return money_targets(
        volume, geo=Geo.TIER1, vertical=Vertical.STANDARD,
        shares={"submit": Decimal("1")}, floor=floor,
        client_budget=budget, exact_targets=exact,
        price_list_fn=lambda *_: {"submit": Decimal("1")},
        assemble_basket_fn=lambda *_: SimpleNamespace(total=real),
    )


def _assert_geometric(targets) -> None:
    amounts = tuple(targets.by_tier.values())
    assert all(isinstance(amount, Decimal) and amount.is_finite() for amount in amounts)
    assert list(amounts) == sorted(amounts)
    with localcontext() as context:
        context.prec = 60
        ratios = [later / earlier for earlier, later in zip(amounts, amounts[1:])]
        assert max(ratios) - min(ratios) <= max(ratios) * Decimal("1e-26")


@pytest.mark.parametrize(
    "floor,real,basic,maximal",
    [
        ("500", "32000", "2000", "8000"),
        ("300", "8100", "900", "2700"),
        ("20000", "160000", "40000", "80000"),
    ],
)
def test_automatic_targets_have_equal_multiplicative_steps(
    floor: str, real: str, basic: str, maximal: str,
) -> None:
    targets, diagnostics = _targets(Decimal(real), floor=Decimal(floor))
    assert tuple(targets.by_tier.values()) == tuple(map(Decimal, (floor, basic, maximal, real)))
    assert diagnostics == ()
    _assert_geometric(targets)


@pytest.mark.parametrize("budget", [None, Decimal("500"), Decimal("800"), Decimal("9747")])
def test_named_budget_is_the_lower_endpoint_and_does_not_change_real(budget) -> None:
    targets, diagnostics = _targets(Decimal("9747"), budget=budget)
    assert targets.minimal == (budget if budget is not None else Decimal("500"))
    assert targets.real == Decimal("9747")
    assert diagnostics == ()
    _assert_geometric(targets)


@pytest.mark.parametrize(
    "minimum,real,basic_cents,maximal_cents",
    [
        ("500", "9747", "1345.67", "3621.63"),
        ("500", "500.01", "500.00", "500.01"),
        ("2000", "9747", "3390.86", "5748.98"),
        ("9746.99", "9747", "9746.99", "9747.00"),
    ],
)
def test_intermediate_cent_oracles_do_not_quantize_money_targets(
    minimum, real, basic_cents, maximal_cents,
) -> None:
    targets, _ = _targets(Decimal(real), budget=Decimal(minimum))
    assert targets.basic.quantize(Decimal("0.01")) == Decimal(basic_cents)
    assert targets.maximal.quantize(Decimal("0.01")) == Decimal(maximal_cents)
    _assert_geometric(targets)


def test_broad_finite_real_retains_cent_precision_against_independent_cube_roots() -> None:
    targets, _ = _targets(Decimal("1e300"))
    with localcontext(Context(prec=360, rounding=ROUND_HALF_EVEN)):
        # Cubed endpoint identities are independent of weighted logarithms.
        expected_basic = (targets.minimal ** 2 * targets.real) ** (Decimal("1") / 3)
        expected_maximal = (targets.minimal * targets.real ** 2) ** (Decimal("1") / 3)
        cents = Decimal("0.01")
        assert targets.basic.quantize(cents) == expected_basic.quantize(cents)
        assert targets.maximal.quantize(cents) == expected_maximal.quantize(cents)


@pytest.mark.parametrize(
    "floor,real,expected_basic,expected_maximal",
    [
        ("500", "500.0000000000000000000000001", None, None),
        ("1e-999998", "1e1000", "1e-666332", "1e-332666"),
        ("500", "1e300", None, None),
        ("500", "1e1000", None, None),
        ("1e300", "8e300", "2e300", "4e300"),
    ],
)
def test_decimal_boundaries_remain_finite_ordered_and_context_local(
    floor, real, expected_basic, expected_maximal,
) -> None:
    before = (getcontext().prec, getcontext().Emin, getcontext().Emax)
    targets, _ = _targets(Decimal(real), floor=Decimal(floor))
    assert (getcontext().prec, getcontext().Emin, getcontext().Emax) == before
    assert targets.minimal == Decimal(floor)
    assert targets.real == Decimal(real)
    _assert_geometric(targets)
    if expected_basic is not None:
        for actual, expected in (
            (targets.basic, Decimal(expected_basic)),
            (targets.maximal, Decimal(expected_maximal)),
        ):
            assert abs(actual / expected - 1) <= Decimal("1e-26")


@pytest.mark.parametrize("precision,rounding", [(6, ROUND_DOWN), (18, ROUND_CEILING), (50, ROUND_DOWN)])
@pytest.mark.parametrize("real", ["500.01", "9747", "1e300"])
def test_proposal_spacing_is_independent_of_ambient_decimal_context(precision, rounding, real) -> None:
    expected, _ = _targets(Decimal(real))
    with localcontext() as context:
        context.prec = precision
        context.rounding = rounding
        context.traps[Inexact] = True
        actual, _ = _targets(Decimal(real))
        assert (context.prec, context.rounding, context.traps[Inexact]) == (precision, rounding, True)
    assert actual == expected
    _assert_geometric(actual)


@pytest.mark.parametrize("real,demand", [("0", "0"), ("20", "1"), ("900", "0")])
def test_existing_real_floor_collapse_remains_identical(real: str, demand: str) -> None:
    targets, diagnostics = _targets(Decimal(real), demand=Decimal(demand))
    assert tuple(targets.by_tier.values()) == (Decimal("500"),) * 4
    assert [item.code for item in diagnostics] == ["BUDGET_BELOW_MINIMUM"]


@pytest.mark.parametrize("gap", [-100, 0, 200])
@pytest.mark.parametrize("geo,vertical", [("tier1", "standard"), ("tier2", "competitive"), ("emerging", "high_competition")])
def test_public_proposals_keep_volume_prices_real_and_joint_allocator(gap, geo, vertical) -> None:
    analysis = min_only_analysis(client_rd=5000, competitor_rd=5000 + gap, growth=2400)
    before = deepcopy(analysis)
    settings = {
        "geo": geo, "vertical": vertical,
        "horizon_months": 12,
        "shares": {"crowd": "0.25", "article": "0.25", "submit": "0.5"},
    }
    result = compute_tariffs(analysis, settings)
    assert analysis == before
    assert result.volume.G == Decimal(gap)
    assert result.D == Decimal("200") + max(Decimal("0"), Decimal(gap)) / 12
    assert result.k == Decimal("0.625")
    assert result.L == result.D / result.k
    prices = price_list(geo, vertical)
    unit = sum((result.shares[key] * prices[key] for key in result.shares), Decimal("0"))
    real_basket = assemble_basket(unit * result.L, geo, vertical, result.shares)
    assert result.targets.real == real_basket.total
    _assert_geometric(result.targets)
    assert result.document["target_mapping"] == {
        "mode": "competitor_proposal", "complete": False,
        "target_input_sha256": None, "delivery_authority": False,
        "unresolved_decisions": [],
    }
    independent = assemble_tariffs(
        dict(zip(("starter", "standard", "growth", "scale"), tuple(result.targets.by_tier.values()))),
        geo, vertical, result.shares,
    )
    assert result.tariff_set == independent
    baskets = list(result.tariff_set.tariffs.values())
    assert result.tariff_set.monotonicity_holds is True
    for earlier, later in zip(baskets, baskets[1:]):
        assert earlier.total <= later.total <= later.target
        assert all(later.qty(key) >= quantity for key, quantity in earlier.quantities.items())


def test_exact_operator_targets_keep_identity_and_provenance() -> None:
    exact = dict(zip(("starter", "standard", "growth", "scale"), map(Decimal, ("800", "900", "1000", "1100"))))
    before = deepcopy(exact)
    targets, diagnostics = _targets(Decimal("32000"), budget=exact["starter"], exact=exact)
    assert exact == before
    assert all(actual is expected for actual, expected in zip(tuple(targets.by_tier.values()), exact.values()))
    assert diagnostics == ()
    result = compute_tariffs(
        min_only_analysis(client_rd=5000, competitor_rd=4900, growth=2400),
        {"geo": "tier1", "vertical": "standard", "client_budget": 800, "tariff_targets": exact},
    )
    assert tuple(result.targets.by_tier.values()) == tuple(exact.values())
    assert result.document["target_mapping"] == {
        "mode": "operator_exact", "complete": True,
        "target_input_sha256": target_input_sha256(exact),
        "delivery_authority": True,
        "unresolved_decisions": [],
    }
    assert {key: block["target_amount"] for key, block in result.document["tariffs"].items()} == exact


@pytest.mark.parametrize("exact_route", [False, True])
@pytest.mark.parametrize(
    "budget,message",
    [("400", "below geo floor 500"), ("1100", "above computed benchmark 1000")],
)
def test_d54_invalid_budget_precedes_exact_minimum_mismatch(exact_route, budget, message) -> None:
    exact = {key: Decimal("500") for key in ("starter", "standard", "growth", "scale")}
    with pytest.raises(TariffsInputError, match=message) as caught:
        _targets(Decimal("1000"), budget=Decimal(budget), exact=exact if exact_route else None)
    assert caught.value.code == "FAILED"


def test_valid_budget_still_requires_matching_exact_minimum() -> None:
    exact = {key: Decimal("500") for key in ("starter", "standard", "growth", "scale")}
    with pytest.raises(TariffsInputError, match="tariff_targets.starter must equal client_budget.amount"):
        _targets(Decimal("1000"), budget=Decimal("600"), exact=exact)
