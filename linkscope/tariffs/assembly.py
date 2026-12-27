"""Integer tariff baskets from money targets.

Public: assemble_basket(target, geo, vertical, shares=None) -> Basket
        assemble_tariffs(targets, geo, vertical, ...) -> TariffSet
  input:  money targets + geo/vertical (or custom_prices) + optional type shares
  output: integer quantities per TYPE_KEYS; prices from linkscope.tariffs.prices
          or an explicit custom PricingTable.

Proportions, monotonicity, and the 1-2% tolerance band cannot hold together on
integer quantities. This module runs the proportional integer assembly,
cheapest-type remainder fill, and joint monotonic lift across ordered tiers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum
from typing import Iterable, Mapping, Sequence

from linkscope.tariffs.prices import (
    BASE_PRICES,
    CURRENCY,
    EXAMPLE_NONSPAM_SHARES,
    GEO_ALIASES,
    HOMEPAGE_USES_OUTREACH,
    MIN_BUDGET,
    OUTREACH_PRICES,
    TYPE_KEYS,
    VERTICAL_ALIASES,
    cheapest_type,
)

TARIFF_MIX_DEVIATES = "TARIFF_MIX_DEVIATES"
TARIFF_MONOTONICITY_BROKEN = "TARIFF_MONOTONICITY_BROKEN"

MIX_DEVIATES_THRESHOLD_PP = Decimal("10")

TOLERANCE_LOW = Decimal("0.01")
TOLERANCE_HIGH = Decimal("0.02")

TARIFF_ORDER: tuple[str, ...] = ("starter", "standard", "growth", "scale")

TARIFF_ALIASES: dict[str, str] = {
    "starter": "starter",
    "standard": "standard",
    "growth": "growth",
    "scale": "scale",
}

_VERTICAL_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

ZERO = Decimal("0")
ONE = Decimal("1")


class Geo(Enum):
    TIER1 = "tier1"
    TIER2 = "tier2"
    EMERGING = "emerging"


class Vertical(Enum):
    STANDARD = "standard"
    COMPETITIVE = "competitive"
    HIGH_COMPETITION = "high_competition"


class VerticalRequiredError(ValueError):
    """Outreach price depends on vertical; vertical must be explicitly provided."""


class TariffOrderError(ValueError):
    """Named tariff sums decrease; monotonicity forbids silent reorder."""


@dataclass(frozen=True)
class StrongCompetitorPolicy:
    """Optional policy that raises the minimum budget floor above a threshold."""

    threshold: Decimal | None = None
    raised_minimum: Decimal | None = None


@dataclass(frozen=True)
class Basket:
    quantities: dict[str, int]
    prices: dict[str, Decimal]
    target: Decimal
    total: Decimal
    remainder: Decimal
    n_links: int
    included_types: tuple[str, ...]
    dropped_types: tuple[str, ...]
    target_shares: dict[str, Decimal]
    shares_used: dict[str, Decimal]
    mix_deviation_pp: dict[str, Decimal]
    unit_cost: Decimal
    n_proportional: int
    warnings: tuple[str, ...]
    in_tolerance: bool
    in_strict_tolerance: bool
    tolerance_exception: bool
    requires_review: bool
    currency: str
    geo: str
    vertical: str

    def qty(self, type_key: str) -> int:
        return self.quantities.get(type_key, 0)


@dataclass(frozen=True)
class TariffSet:
    tariffs: dict[str, Basket]
    warnings: tuple[str, ...]
    requires_review: bool
    monotonicity_enabled: bool
    monotonicity_holds: bool
    currency: str
    geo: str
    vertical: str


def _label_str(value: Enum | str | None, default: str = "default") -> str:
    if value is None:
        return default
    if isinstance(value, Enum):
        return str(value.value)
    return str(value).strip().lower() or default


def parse_geo(value: Geo | str) -> Geo:
    if isinstance(value, Geo):
        return value
    key = GEO_ALIASES.get(str(value).strip().lower())
    if key is None:
        raise ValueError(f"unknown geo: {value!r}")
    return Geo(key)


def parse_vertical(value: Vertical | str | None) -> Vertical | str:
    if value is None or isinstance(value, bool):
        raise VerticalRequiredError(
            "vertical is required (standard, competitive, high_competition, or a custom lowercase slug)"
        )
    if isinstance(value, Vertical):
        return value
    raw = str(value).strip().lower()
    if not raw:
        raise VerticalRequiredError(
            "vertical is required (standard, competitive, high_competition, or a custom lowercase slug)"
        )
    key = VERTICAL_ALIASES.get(raw)
    if key is not None:
        return Vertical(key)
    if _VERTICAL_SLUG_RE.fullmatch(raw):
        return raw
    raise VerticalRequiredError(
        f"invalid vertical {value!r}; expected lowercase slug such as standard, competitive, high_competition, or saas"
    )


def parse_tariff_name(value: str) -> str:
    key = TARIFF_ALIASES.get(str(value).strip().lower())
    if key is None:
        raise ValueError(f"unknown tariff name: {value!r}")
    return key


def price_list(geo: Geo | str, vertical: Vertical | str | None) -> dict[str, Decimal]:
    """Unit prices for the market and vertical."""
    geo_key = parse_geo(geo).value
    parsed_v = parse_vertical(vertical)
    vert_key = parsed_v.value if isinstance(parsed_v, Vertical) else parsed_v
    prices = dict(BASE_PRICES[geo_key])
    geo_outreach = OUTREACH_PRICES[geo_key]
    outreach = geo_outreach.get(vert_key, geo_outreach["standard"])
    prices["article"] = outreach
    if HOMEPAGE_USES_OUTREACH:
        prices["main"] = outreach
    return prices


def geo_floor(
    geo: Geo | str,
    *,
    competitor_strength: Decimal | int | float | str | None = None,
    policy: StrongCompetitorPolicy | None = None,
    strong_competitor_threshold: Decimal | int | float | str | None = None,
    raised_minimum: Decimal | int | float | str | None = None,
    base_floor: Decimal | int | float | str | None = None,
) -> Decimal:
    """Minimum monthly budget floor, optionally raised by a strong-competitor policy."""
    if base_floor is not None:
        floor = _money(base_floor)
    else:
        geo_key = parse_geo(geo).value
        floor = MIN_BUDGET[geo_key]
    threshold = None
    raised = None
    if policy is not None:
        threshold = policy.threshold
        raised = policy.raised_minimum
    if strong_competitor_threshold is not None:
        threshold = _money(strong_competitor_threshold)
    if raised_minimum is not None:
        raised = _money(raised_minimum)
    if threshold is None or competitor_strength is None or raised is None:
        return floor
    if _money(competitor_strength) >= threshold:
        return max(floor, raised)
    return floor


def assemble_basket(
    target: Decimal | int | float | str,
    geo: Geo | str,
    vertical: Vertical | str | None,
    shares: Mapping[str, Decimal | int | float | str] | None = None,
    *,
    mix_threshold_pp: Decimal | int | float | str = MIX_DEVIATES_THRESHOLD_PP,
    custom_prices: Mapping[str, Decimal] | None = None,
    currency: str | None = None,
) -> Basket:
    """Assemble one integer basket for one target sum."""
    if custom_prices is not None:
        prices = {str(k): _money(v) for k, v in custom_prices.items()}
        geo_str = _label_str(geo)
        vert_str = _label_str(vertical)
        ccy = currency or CURRENCY.get(geo_str, "USD")
    else:
        geo_e = parse_geo(geo)
        vert_e = parse_vertical(vertical)
        prices = price_list(geo_e, vert_e)
        geo_str = geo_e.value
        vert_str = vert_e.value if isinstance(vert_e, Vertical) else vert_e
        ccy = currency or CURRENCY[geo_str]

    target_d = _money(target)
    if target_d < ZERO:
        raise ValueError("target must be >= 0")
    raw_shares = EXAMPLE_NONSPAM_SHARES if shares is None else shares
    target_shares = _normalize(_as_decimal_map(raw_shares))
    return _assemble(
        target_d,
        prices,
        target_shares,
        geo=geo_str,
        vertical=vert_str,
        currency=ccy,
        mix_threshold_pp=_money(mix_threshold_pp),
    )


def assemble_tariffs(
    targets: Mapping[str, Decimal | int | float | str],
    geo: Geo | str,
    vertical: Vertical | str | None,
    shares: Mapping[str, Decimal | int | float | str] | None = None,
    *,
    monotonicity: bool = True,
    mix_threshold_pp: Decimal | int | float | str = MIX_DEVIATES_THRESHOLD_PP,
    custom_prices: Mapping[str, Decimal] | None = None,
    currency: str | None = None,
    tier_order: Sequence[str] | None = None,
) -> TariffSet:
    """Assemble named tariffs jointly, ascending by sum."""
    return _assemble_tariffs(
        targets,
        geo,
        vertical,
        shares,
        monotonicity=monotonicity,
        mix_threshold_pp=mix_threshold_pp,
        receivers=None,
        custom_prices=custom_prices,
        currency=currency,
        tier_order=tier_order,
    )


def assemble_tariffs_for_receivers(
    targets: Mapping[str, Decimal | int | float | str],
    geo: Geo | str,
    vertical: Vertical | str | None,
    shares: Mapping[str, Decimal | int | float | str],
    receivers: Iterable[str],
    *,
    monotonicity: bool = True,
    custom_prices: Mapping[str, Decimal] | None = None,
    currency: str | None = None,
    tier_order: Sequence[str] | None = None,
) -> TariffSet:
    """assemble_tariffs where only ``receivers`` may ever receive a unit."""
    return _assemble_tariffs(
        targets,
        geo,
        vertical,
        shares,
        monotonicity=monotonicity,
        mix_threshold_pp=MIX_DEVIATES_THRESHOLD_PP,
        receivers=frozenset(receivers),
        custom_prices=custom_prices,
        currency=currency,
        tier_order=tier_order,
    )


def _resolve_named_targets(
    targets: Mapping[str, Decimal | int | float | str],
    tier_order: Sequence[str] | None,
) -> tuple[dict[str, Decimal], tuple[str, ...]]:
    if tier_order is not None:
        order = tuple(str(name) for name in tier_order)
        named = {str(raw_name): _money(raw_sum) for raw_name, raw_sum in targets.items()}
        for name in named:
            if name not in order:
                order = (*order, name)
        return named, order

    if all(str(name).strip().lower() in TARIFF_ALIASES for name in targets):
        named = {parse_tariff_name(raw_name): _money(raw_sum) for raw_name, raw_sum in targets.items()}
        return named, TARIFF_ORDER

    named = {str(raw_name): _money(raw_sum) for raw_name, raw_sum in targets.items()}
    return named, tuple(named.keys())


def _assemble_tariffs(
    targets: Mapping[str, Decimal | int | float | str],
    geo: Geo | str,
    vertical: Vertical | str | None,
    shares: Mapping[str, Decimal | int | float | str] | None,
    *,
    monotonicity: bool,
    mix_threshold_pp: Decimal | int | float | str,
    receivers: frozenset[str] | None,
    custom_prices: Mapping[str, Decimal] | None = None,
    currency: str | None = None,
    tier_order: Sequence[str] | None = None,
) -> TariffSet:
    if custom_prices is not None:
        prices = {str(k): _money(v) for k, v in custom_prices.items()}
        geo_str = _label_str(geo)
        vert_str = _label_str(vertical)
        ccy = currency or CURRENCY.get(geo_str, "USD")
    else:
        geo_e = parse_geo(geo)
        vert_e = parse_vertical(vertical)
        prices = price_list(geo_e, vert_e)
        geo_str = geo_e.value
        vert_str = vert_e.value if isinstance(vert_e, Vertical) else vert_e
        ccy = currency or CURRENCY[geo_str]

    raw_shares = EXAMPLE_NONSPAM_SHARES if shares is None else shares
    target_shares = _normalize(_as_decimal_map(raw_shares))
    mix_pp = _money(mix_threshold_pp)

    named, active_order = _resolve_named_targets(targets, tier_order)

    order_ok = _named_order_holds(named, active_order)
    if monotonicity and not order_ok:
        raise TariffOrderError(
            "named tariff sums decrease; monotonicity is on, refusing to silently reorder"
        )

    joint = _JointAssembly(
        geo=geo_str,
        vertical=vert_str,
        currency=ccy,
        prices=prices,
        target_shares=target_shares,
        mix_threshold_pp=mix_pp,
        tier_order=active_order,
        receivers=receivers,
    )
    assembled = joint.build(named, monotonicity=monotonicity)
    return joint.publish(assembled, monotonicity=monotonicity, order_ok=order_ok)


@dataclass(frozen=True)
class _JointAssembly:
    """Normalized joint-assembly context for one tier set."""

    geo: str
    vertical: str
    currency: str
    prices: Mapping[str, Decimal]
    target_shares: Mapping[str, Decimal]
    mix_threshold_pp: Decimal
    tier_order: tuple[str, ...] = TARIFF_ORDER
    receivers: frozenset[str] | None = None

    def build(
        self, named: Mapping[str, Decimal], *, monotonicity: bool
    ) -> dict[str, Basket]:
        """Carry only the immediate predecessor through ascending money targets."""
        assembled: dict[str, Basket] = {}
        previous: Basket | None = None
        for name, target in sorted(
            named.items(),
            key=lambda item: (
                item[1],
                self.tier_order.index(item[0]) if item[0] in self.tier_order else len(self.tier_order),
                item[0],
            ),
        ):
            basket = _assemble(
                target,
                self.prices,
                self.target_shares,
                geo=self.geo,
                vertical=self.vertical,
                currency=self.currency,
                mix_threshold_pp=self.mix_threshold_pp,
                receivers=self.receivers,
            )
            if monotonicity and previous is not None:
                basket = _enforce_monotonicity(
                    basket,
                    previous,
                    self.prices,
                    self.target_shares,
                    mix_threshold_pp=self.mix_threshold_pp,
                    receivers=self.receivers,
                )
            assembled[name] = basket
            previous = basket
        return assembled

    def publish(
        self,
        assembled: Mapping[str, Basket],
        *,
        monotonicity: bool,
        order_ok: bool,
    ) -> TariffSet:
        """Project canonical tier order, then reduce warnings in that same order."""
        ordered: dict[str, Basket] = {}
        for name in self.tier_order:
            if name in assembled:
                ordered[name] = assembled[name]
        for name, basket in assembled.items():
            if name not in ordered:
                ordered[name] = basket

        holds = _type_monotonicity_holds(ordered)
        warnings: list[str] = []
        for basket in ordered.values():
            warnings.extend(basket.warnings)
        requires_review = not order_ok
        if monotonicity and not holds:
            warnings.append(TARIFF_MONOTONICITY_BROKEN)
            requires_review = True

        return TariffSet(
            tariffs=ordered,
            warnings=_unique_warnings(warnings),
            requires_review=requires_review,
            monotonicity_enabled=monotonicity,
            monotonicity_holds=holds,
            currency=self.currency,
            geo=self.geo,
            vertical=self.vertical,
        )


def _assemble(
    target: Decimal,
    prices: Mapping[str, Decimal],
    target_shares: Mapping[str, Decimal],
    *,
    geo: str,
    vertical: str,
    currency: str,
    mix_threshold_pp: Decimal,
    extra_warnings: Sequence[str] = (),
    requires_review: bool = False,
    receivers: frozenset[str] | None = None,
) -> Basket:
    priced_types = [
        key
        for key, value in prices.items()
        if value > 0 and (receivers is None or key in receivers)
    ]
    active = {
        key: target_shares.get(key, ZERO)
        for key in priced_types
        if target_shares.get(key, ZERO) > ZERO
    }
    dropped: list[str] = [
        key
        for key, share in target_shares.items()
        if share > ZERO and key not in active
    ]

    shares_used: dict[str, Decimal] = {}
    unit = ZERO
    n_prop = 0
    quantities = {key: 0 for key in TYPE_KEYS}

    if active:
        while True:
            shares_used = _normalize(active)
            unit = _unit_cost(shares_used, prices)
            if unit <= ZERO:
                n_prop = 0
                break
            n_prop = int(target // unit)
            to_drop = [
                key
                for key, share in shares_used.items()
                if Decimal(n_prop) * share < ONE
            ]
            if not to_drop:
                break
            for key in to_drop:
                del active[key]
                dropped.append(key)
            if not active:
                shares_used = {}
                unit = ZERO
                n_prop = 0
                break
        for key, share in shares_used.items():
            quantities[key] = int(Decimal(n_prop) * share)

    quantities = _fill_remainder(quantities, prices, target, receivers)
    return _finish_basket(
        quantities,
        prices,
        target,
        target_shares,
        shares_used=shares_used,
        dropped=dropped,
        unit_cost=unit,
        n_proportional=n_prop,
        geo=geo,
        vertical=vertical,
        currency=currency,
        mix_threshold_pp=mix_threshold_pp,
        extra_warnings=extra_warnings,
        requires_review=requires_review,
        receivers=receivers,
    )


def _enforce_monotonicity(
    current: Basket,
    previous: Basket,
    prices: Mapping[str, Decimal],
    target_shares: Mapping[str, Decimal],
    *,
    mix_threshold_pp: Decimal,
    receivers: frozenset[str] | None = None,
) -> Basket:
    """Raise quantities to the previous tariff; if over target, shift cheaper."""
    qty = {key: current.qty(key) for key in TYPE_KEYS}
    for key in TYPE_KEYS:
        qty[key] = max(qty[key], previous.qty(key))

    if _cost(qty, prices) <= current.target:
        qty = _fill_remainder(qty, prices, current.target, receivers)
        return _finish_basket(
            qty,
            prices,
            current.target,
            target_shares,
            shares_used=current.shares_used,
            dropped=list(current.dropped_types),
            unit_cost=current.unit_cost,
            n_proportional=current.n_proportional,
            geo=current.geo,
            vertical=current.vertical,
            currency=current.currency,
            mix_threshold_pp=mix_threshold_pp,
            extra_warnings=(),
            requires_review=False,
            receivers=receivers,
        )

    while _cost(qty, prices) > current.target:
        candidates = [
            key
            for key in TYPE_KEYS
            if qty.get(key, 0) > previous.qty(key) and prices.get(key, ZERO) > ZERO
        ]
        if not candidates:
            return replace(
                current,
                warnings=_unique_warnings(
                    current.warnings + (TARIFF_MONOTONICITY_BROKEN,)
                ),
                requires_review=True,
            )
        key = max(
            candidates,
            key=lambda item: (prices[item], -TYPE_KEYS.index(item) if item in TYPE_KEYS else 0),
        )
        qty[key] -= 1

    qty = _fill_remainder(qty, prices, current.target, receivers)
    return _finish_basket(
        qty,
        prices,
        current.target,
        target_shares,
        shares_used=current.shares_used,
        dropped=list(current.dropped_types),
        unit_cost=current.unit_cost,
        n_proportional=current.n_proportional,
        geo=current.geo,
        vertical=current.vertical,
        currency=current.currency,
        mix_threshold_pp=mix_threshold_pp,
        extra_warnings=(),
        requires_review=False,
        receivers=receivers,
    )


def _fill_remainder(
    quantities: Mapping[str, int],
    prices: Mapping[str, Decimal],
    target: Decimal,
    receivers: frozenset[str] | None = None,
) -> dict[str, int]:
    qty = {key: int(quantities.get(key, 0)) for key in TYPE_KEYS}
    spent = _cost(qty, prices)
    if spent > target:
        return qty
    cheap = _cheapest_receiver(prices, receivers)
    if cheap is None:
        return qty
    price = prices[cheap]
    if price <= ZERO:
        return qty
    extra = int((target - spent) // price)
    if extra:
        qty[cheap] = qty.get(cheap, 0) + extra
    return qty


def _cheapest_receiver(
    prices: Mapping[str, Decimal], receivers: frozenset[str] | None
) -> str | None:
    """Return the cheapest priced link type, respecting receiver constraints."""
    if receivers is None:
        return cheapest_type(prices)
    priced = {key: prices[key] for key in receivers if prices.get(key, ZERO) > ZERO}
    return cheapest_type(priced) if priced else None


def _finish_basket(
    quantities: Mapping[str, int],
    prices: Mapping[str, Decimal],
    target: Decimal,
    target_shares: Mapping[str, Decimal],
    *,
    shares_used: Mapping[str, Decimal],
    dropped: Iterable[str],
    unit_cost: Decimal,
    n_proportional: int,
    geo: str,
    vertical: str,
    currency: str,
    mix_threshold_pp: Decimal,
    extra_warnings: Sequence[str],
    requires_review: bool,
    receivers: frozenset[str] | None = None,
) -> Basket:
    qty = {key: int(quantities.get(key, 0)) for key in TYPE_KEYS}
    for key, value in quantities.items():
        qty.setdefault(key, int(value))
    total = _cost(qty, prices)
    if total > target:
        raise RuntimeError(f"basket total {total} exceeds target {target}")
    remainder = target - total
    n_links = sum(qty.values())
    included = tuple(key for key in TYPE_KEYS if qty.get(key, 0) > 0)
    dropped_tuple = tuple(dict.fromkeys(dropped))
    deviations = _mix_deviation_pp(qty, target_shares)
    warnings = list(extra_warnings)
    if any(dev > mix_threshold_pp for dev in deviations.values()):
        warnings.append(TARIFF_MIX_DEVIATES)

    in_strict = _within_band(total, target, TOLERANCE_LOW)
    in_tol = _within_band(total, target, TOLERANCE_HIGH)
    tolerance_exception = False
    if not in_tol:
        included_prices = [prices[key] for key in included if prices.get(key, ZERO) > ZERO]
        cheapest_included = min(included_prices) if included_prices else None
        if cheapest_included is not None and remainder < cheapest_included:
            tolerance_exception = True
        elif cheapest_included is None:
            cheap = _cheapest_receiver(prices, receivers)
            if cheap is None or remainder < prices[cheap]:
                tolerance_exception = True

    return Basket(
        quantities=qty,
        prices=dict(prices),
        target=target,
        total=total,
        remainder=remainder,
        n_links=n_links,
        included_types=included,
        dropped_types=dropped_tuple,
        target_shares=dict(target_shares),
        shares_used=dict(shares_used),
        mix_deviation_pp=deviations,
        unit_cost=unit_cost,
        n_proportional=n_proportional,
        warnings=_unique_warnings(warnings),
        in_tolerance=in_tol,
        in_strict_tolerance=in_strict,
        tolerance_exception=tolerance_exception,
        requires_review=requires_review,
        currency=currency,
        geo=geo,
        vertical=vertical,
    )


def _mix_deviation_pp(
    quantities: Mapping[str, int],
    target_shares: Mapping[str, Decimal],
) -> dict[str, Decimal]:
    total_q = sum(quantities.values())
    keys = list(dict.fromkeys([*TYPE_KEYS, *target_shares.keys(), *quantities.keys()]))
    out: dict[str, Decimal] = {}
    for key in keys:
        actual = (Decimal(quantities.get(key, 0)) / Decimal(total_q)) if total_q else ZERO
        target_share = target_shares.get(key, ZERO)
        out[key] = abs(actual - target_share) * Decimal("100")
    return out


def _within_band(total: Decimal, target: Decimal, band: Decimal) -> bool:
    if target <= ZERO:
        return total == ZERO
    if total > target:
        return False
    return (target - total) / target <= band


def _named_order_holds(
    named: Mapping[str, Decimal],
    order: Sequence[str] = TARIFF_ORDER,
) -> bool:
    sequence = [named[name] for name in order if name in named]
    return all(sequence[i] <= sequence[i + 1] for i in range(len(sequence) - 1))


def _type_monotonicity_holds(tariffs: Mapping[str, Basket]) -> bool:
    items = list(tariffs.values())
    for prev, nxt in zip(items, items[1:]):
        if nxt.n_links < prev.n_links:
            return False
        if nxt.total < prev.total:
            return False
        keys = set(prev.quantities) | set(nxt.quantities)
        for key in keys:
            if nxt.qty(key) < prev.qty(key):
                return False
    return True


def _unit_cost(
    shares: Mapping[str, Decimal],
    prices: Mapping[str, Decimal],
) -> Decimal:
    return sum(
        (shares.get(key, ZERO) * prices[key] for key in shares if key in prices),
        ZERO,
    )


def _cost(quantities: Mapping[str, int], prices: Mapping[str, Decimal]) -> Decimal:
    return sum(
        (Decimal(quantities.get(key, 0)) * prices[key] for key in quantities if key in prices),
        ZERO,
    )


def _normalize(shares: Mapping[str, Decimal]) -> dict[str, Decimal]:
    positive = {key: value for key, value in shares.items() if value > ZERO}
    total = sum(positive.values(), ZERO)
    if total <= ZERO:
        return {}
    return {key: value / total for key, value in positive.items()}


def _as_decimal_map(
    shares: Mapping[str, Decimal | int | float | str],
) -> dict[str, Decimal]:
    return {str(key): _money(value) for key, value in shares.items()}


def _money(value: Decimal | int | float | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        return Decimal(value)
    return Decimal(str(value))


def _unique_warnings(codes: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes:
        if code not in seen:
            seen.add(code)
            out.append(code)
    return tuple(out)


def west_unit_cost_white() -> Decimal:
    """Reference unit cost for one benchmark link in the default tier1 standard market."""
    prices = price_list(Geo.TIER1, Vertical.STANDARD)
    return _unit_cost(EXAMPLE_NONSPAM_SHARES, prices)


def format_basket(basket: Basket) -> str:
    """One-line summary for a visual check."""
    parts = [f"{key}={basket.qty(key)}" for key in TYPE_KEYS if basket.qty(key)]
    mix = ",".join(basket.warnings) if basket.warnings else "-"
    return (
        f"target={basket.target} total={basket.total} "
        f"links={basket.n_links} [{', '.join(parts) or 'empty'}] "
        f"rem={basket.remainder} warnings={mix}"
    )
