"""Construct money targets for any TierProfile while delegating integer allocation to assembly."""

from __future__ import annotations

from collections.abc import Callable
from decimal import MAX_EMAX, MIN_EMIN, ROUND_HALF_EVEN, Context, Decimal, localcontext
from typing import Any, Mapping

from linkscope.pipeline.status import DiagnosticCode
from linkscope.tariffs.assembly import Basket, Geo, Vertical
from linkscope.tariffs.constants import ONE, ZERO
from linkscope.tariffs.models import Diagnostic, MoneyTargets, TariffsInputError, Volume
from linkscope.tariffs.profiles import DEFAULT_PROFILE, TierProfile, TierSpec

PriceListFn = Callable[[Any, Any], dict[str, Decimal]]
AssembleBasketFn = Callable[..., Basket]


def money_targets(
    volume: Volume,
    *,
    geo: Geo | str,
    vertical: Vertical | str,
    shares: Mapping[str, Decimal],
    floor: Decimal,
    client_budget: Decimal | None,
    exact_targets: Mapping[str, Decimal] | None,
    price_list_fn: PriceListFn,
    assemble_basket_fn: AssembleBasketFn,
    profile: TierProfile = DEFAULT_PROFILE,
    custom_prices: Mapping[str, Decimal] | None = None,
    currency: str | None = None,
) -> tuple[MoneyTargets, tuple[Diagnostic, ...]]:
    diags: list[Diagnostic] = []
    real = cost_of_volume(
        volume.L,
        geo,
        vertical,
        shares,
        price_list_fn=price_list_fn,
        assemble_basket_fn=assemble_basket_fn,
        custom_prices=custom_prices,
        currency=currency,
    )
    if volume.D == ZERO or real < floor:
        diags.append(
            Diagnostic(
                code=DiagnosticCode.BUDGET_BELOW_MINIMUM.value,
                detail=(
                    f"real cost {real} raised to geo floor {floor}"
                    if real < floor
                    else f"D=0; real uses geo floor {floor}"
                ),
            )
        )
        real = floor

    anchor_id = profile.resolved_anchor_tier

    if exact_targets is not None:
        anchor_target = exact_targets[anchor_id]
        if client_budget is not None:
            _validate_budget_range(client_budget, floor=floor, real=real)
            if anchor_target != client_budget:
                raise TariffsInputError(
                    f"tariff_targets.{anchor_id} must equal client_budget.amount"
                )
        return (
            MoneyTargets.from_mapping(
                {spec.id: exact_targets[spec.id] for spec in profile.tiers}
            ),
            tuple(diags),
        )

    minimal = floor
    if client_budget is not None:
        _validate_budget_range(client_budget, floor=floor, real=real)
        minimal = client_budget

    by_tier = _compute_profile_targets(profile.tiers, minimal=minimal, real=real, floor=floor)
    return MoneyTargets.from_mapping(by_tier), tuple(diags)


def _compute_profile_targets(
    tiers: tuple[TierSpec, ...],
    *,
    minimal: Decimal,
    real: Decimal,
    floor: Decimal,
) -> dict[str, Decimal]:
    count = len(tiers)
    precision = max(
        28,
        real.adjusted() + 3,
        len(minimal.as_tuple().digits),
        len(real.as_tuple().digits),
    )

    raw: dict[str, Decimal] = {}
    for index, spec in enumerate(tiers):
        if spec.fixed_budget is not None:
            raw[spec.id] = spec.fixed_budget
        elif spec.budget_multiplier is not None:
            raw[spec.id] = max(floor, real * spec.budget_multiplier)
        elif spec.role == "anchor":
            raw[spec.id] = minimal
        elif spec.role == "benchmark":
            raw[spec.id] = real
        else:
            if spec.interpolation_position is not None:
                raw[spec.id] = _geometric_interp(
                    minimal, real, spec.interpolation_position, precision=precision
                )
            elif count <= 1:
                raw[spec.id] = real
            else:
                raw[spec.id] = _geometric_interp(
                    minimal, real, None, numerator=index, denominator=count - 1, precision=precision
                )

    # Keep endpoint monotonicity for interpolated tiers when rounding near equal endpoints.
    ordered: dict[str, Decimal] = {}
    prev: Decimal | None = None
    for spec in tiers:
        val = raw[spec.id]
        if (
            prev is not None
            and spec.fixed_budget is None
            and spec.budget_multiplier is None
            and val < prev
        ):
            val = prev
        ordered[spec.id] = val
        prev = val
    return ordered


def _geometric_interp(
    low: Decimal,
    high: Decimal,
    position: Decimal | None,
    *,
    numerator: int | None = None,
    denominator: int | None = None,
    precision: int,
) -> Decimal:
    if low == high:
        return low
    if position is not None:
        if position <= ZERO:
            return low
        if position >= ONE:
            return high
    elif numerator is not None and denominator is not None:
        if numerator <= 0:
            return low
        if numerator >= denominator:
            return high
    work_prec = max(precision + 40, 80)
    with localcontext(
        Context(
            prec=work_prec,
            rounding=ROUND_HALF_EVEN,
            Emin=MIN_EMIN,
            Emax=MAX_EMAX,
        )
    ) as context:
        if position is not None:
            pos = position
            one_minus = ONE - pos
        else:
            den = Decimal(denominator)  # type: ignore[arg-type]
            pos = Decimal(numerator) / den  # type: ignore[arg-type]
            one_minus = Decimal(denominator - numerator) / den  # type: ignore[operator]
        e_lo = low.adjusted()
        e_hi = high.adjusted()
        m_lo = low.scaleb(-e_lo)
        m_hi = high.scaleb(-e_hi)
        if position is None and numerator is not None and denominator is not None:
            exp_num = (denominator - numerator) * e_lo + numerator * e_hi
            e_int, exp_rem = divmod(exp_num, denominator)
            e_frac = Decimal(exp_rem) / Decimal(denominator)
        else:
            exp_total = one_minus * Decimal(e_lo) + pos * Decimal(e_hi)
            e_int = int(exp_total.to_integral_value(rounding="ROUND_FLOOR"))
            e_frac = exp_total - Decimal(e_int)
        ln_val = one_minus * m_lo.ln() + pos * m_hi.ln()
        if e_frac != ZERO:
            ln_val += e_frac * Decimal(10).ln()
        mantissa = ln_val.exp()
        value = mantissa.scaleb(e_int)
        context.prec = precision
        value = +value
    return min(high, max(low, value))


def _validate_budget_range(budget: Decimal, *, floor: Decimal, real: Decimal) -> None:
    if budget < floor:
        raise TariffsInputError(f"client budget {budget} below geo floor {floor}")
    if budget > real:
        raise TariffsInputError(
            f"client budget {budget} above computed benchmark {real}"
        )


def cost_of_volume(
    volume_l: Decimal,
    geo: Geo | str,
    vertical: Vertical | str,
    shares: Mapping[str, Decimal],
    *,
    price_list_fn: PriceListFn,
    assemble_basket_fn: AssembleBasketFn,
    custom_prices: Mapping[str, Decimal] | None = None,
    currency: str | None = None,
) -> Decimal:
    """Cost L through the established integer basket allocator."""
    if volume_l <= ZERO:
        return ZERO
    prices = dict(custom_prices) if custom_prices is not None else price_list_fn(geo, vertical)
    unit = mixed_link_price(shares, prices)
    if unit <= ZERO:
        return ZERO
    if custom_prices is not None:
        basket = assemble_basket_fn(
            unit * volume_l,
            geo,
            vertical,
            shares,
            custom_prices=prices,
            currency=currency,
        )
    else:
        basket = assemble_basket_fn(unit * volume_l, geo, vertical, shares)
    return basket.total


def mixed_link_price(
    shares: Mapping[str, Decimal],
    prices: Mapping[str, Decimal],
) -> Decimal:
    eligible = {
        key: shares[key]
        for key, price in prices.items()
        if price.is_finite() and price > ZERO
        and key in shares and shares[key].is_finite() and shares[key] > ZERO
    }
    total = sum(eligible.values(), ZERO)
    if total <= ZERO:
        return ZERO
    return sum(
        (weight / total * prices[key] for key, weight in eligible.items()),
        ZERO,
    )
