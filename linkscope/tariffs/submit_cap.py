"""Shared type-cap arithmetic and capped-alternative budget redistribution.

Pure arithmetic owner with no I/O or stage mutation. Original tier baskets
keep their money-target and readiness semantics intact; redistribution lives
only inside the separately labelled capped alternative and may allocate budget
only to priced types that carry a positive non-spam allocation weight.
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, Mapping

from linkscope.constants import withheld_purchase_types
from linkscope.tariffs.profiles import tier_metadata

TYPE_ROWS: tuple[tuple[str, str], ...] = (
    ("crowd", "Crowd"),
    ("articles", "Articles"),
    ("submits", "Submits"),
    ("homepage", "Homepage"),
    ("pbn", "PBN"),
    ("regional_directory", "Regional directory"),
)
CAPPED_TYPE = "submits"
DEFAULT_SUBMIT_CAP = 200


class OptionsInputError(ValueError):
    """The bundle does not carry the values required to compute capped options."""


def resolve_type_caps(tariffs: Mapping[str, Any]) -> dict[str, int]:
    """Return active per-type monthly caps from a tariffs document (empty = disabled)."""
    return dict(tier_metadata(tariffs).type_caps)


def _decimal(value: Any, *, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise OptionsInputError(f"{field} is missing or not a number")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise OptionsInputError(f"{field} is not a number: {value!r}") from exc
    if not number.is_finite():
        raise OptionsInputError(f"{field} is not finite: {value!r}")
    return number


def _quantities(block: Mapping[str, Any], tariff_id: str) -> dict[str, int]:
    raw = block.get("quantities")
    if not isinstance(raw, Mapping):
        raise OptionsInputError(f"tariffs.{tariff_id}.quantities is missing")
    out: dict[str, int] = {}
    for key, _label in TYPE_ROWS:
        value = raw.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise OptionsInputError(f"tariffs.{tariff_id}.quantities.{key} is not a count")
        out[key] = value
    return out


def _cost(quantities: Mapping[str, int], prices: Mapping[str, Decimal | None]) -> Decimal:
    total = Decimal(0)
    for key, count in quantities.items():
        if count == 0:
            continue
        price = prices.get(key)
        if price is None:
            raise OptionsInputError(f"no unit price for a nonzero quantity of {key}")
        total += price * count
    return total


def _plain(number: Decimal) -> int | float:
    return int(number) if number == number.to_integral_value() else float(number)


def _alternative(
    quantities: Mapping[str, int],
    prices: Mapping[str, Decimal | None],
    target: Decimal | None,
) -> dict[str, Any]:
    total = _cost(quantities, prices)
    return {
        "quantities": dict(quantities),
        "links": sum(quantities.values()),
        "total": _plain(total),
        "unspent_to_target": None if target is None else _plain(target - total),
        "exceeds_target": None if target is None else total > target,
    }


def cap_quantities(
    quantities: Mapping[str, int],
    cap: int,
    *,
    capped_type: str = CAPPED_TYPE,
) -> dict[str, int]:
    """Cap a single link type without adding new types or mutating input."""
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise OptionsInputError("cap must be a positive integer")
    if capped_type not in quantities:
        raise OptionsInputError(f"unknown capped type: {capped_type!r}")
    capped = dict(quantities)
    capped[capped_type] = min(capped[capped_type], cap)
    return capped


def receiver_weights(
    tariffs: Mapping[str, Any], prices: Mapping[str, Decimal | None]
) -> dict[str, Decimal]:
    """Positive allocation weights of priced types eligible to receive freed budget."""
    raw = tariffs.get("type_proportions")
    if not isinstance(raw, Mapping):
        return {}
    barred = _barred_receivers(tariffs)
    out: dict[str, Decimal] = {}
    for key, _label in TYPE_ROWS:
        if key in barred:
            continue
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = Decimal(str(value))
        except (InvalidOperation, ValueError):
            continue
        price = prices.get(key)
        if number.is_finite() and number > 0 and price is not None and price > 0:
            out[key] = number
    return out


def _barred_receivers(tariffs: Mapping[str, Any]) -> frozenset[str]:
    withheld = withheld_purchase_types(tariffs)
    if not withheld:
        return frozenset()
    settings = tariffs.get("settings")
    excluded = settings.get("excluded_link_types") if isinstance(settings, Mapping) else None
    names = excluded if isinstance(excluded, list) else []
    return frozenset(withheld) | frozenset(str(name) for name in names)


def _headroom(
    key: str, quantity: int, cap: int, *, capped_type: str = CAPPED_TYPE
) -> int | None:
    return max(0, cap - quantity) if key == capped_type else None


def _can_receive(
    key: str, quantity: int, cap: int, *, capped_type: str = CAPPED_TYPE
) -> bool:
    room = _headroom(key, quantity, cap, capped_type=capped_type)
    return room is None or room > 0


def redistribute(
    quantities: Mapping[str, int],
    prices: Mapping[str, Decimal | None],
    weights: Mapping[str, Decimal],
    room: Decimal,
    cap: int,
    *,
    capped_type: str = CAPPED_TYPE,
) -> tuple[dict[str, int], Decimal, Decimal]:
    """Spend ``room`` on evidenced types in integer units; return plan, spent, remainder."""
    filled = dict(quantities)
    left = room if room > 0 else Decimal(0)
    receivers = {
        key: weight
        for key, weight in weights.items()
        if key in filled and _can_receive(key, filled[key], cap, capped_type=capped_type)
    }
    if left <= 0 or not receivers:
        return filled, Decimal(0), left
    total_weight = sum(receivers.values())
    for key in sorted(receivers):
        price = prices[key]
        if price is None or price <= 0:
            continue
        units = int((left * receivers[key] / total_weight / price).to_integral_value(ROUND_FLOOR))
        room_left = _headroom(key, filled[key], cap, capped_type=capped_type)
        if room_left is not None:
            units = min(units, room_left)
        if units > 0:
            filled[key] += units
    left -= _cost(filled, prices) - _cost(quantities, prices)
    while True:
        affordable = [
            key
            for key in receivers
            if prices[key] is not None
            and prices[key] > 0
            and prices[key] <= left
            and _can_receive(key, filled[key], cap, capped_type=capped_type)
        ]
        if not affordable:
            break
        key = min(affordable, key=lambda name: (prices[name], -receivers[name], name))
        filled[key] += 1
        left -= prices[key]
    return filled, room - left, left


def _received(
    before: Mapping[str, int],
    after: Mapping[str, int],
    prices: Mapping[str, Decimal | None],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key, _label in TYPE_ROWS:
        units = after[key] - before[key]
        price = prices.get(key)
        if units > 0 and price is not None:
            out[key] = {"units": units, "amount": _plain(price * units)}
    return out


def _applied_prices(
    tariffs: Mapping[str, Any], block: Mapping[str, Any]
) -> dict[str, Decimal | None]:
    own = block.get("unit_prices")
    own = own if isinstance(own, Mapping) else {}
    listed = tariffs.get("price_list")
    listed = listed.get("unit_prices") if isinstance(listed, Mapping) else {}
    listed = listed if isinstance(listed, Mapping) else {}
    prices: dict[str, Decimal | None] = {}
    for key, _label in TYPE_ROWS:
        raw = own.get(key)
        if raw is None:
            raw = listed.get(key)
        price = None if raw is None else _decimal(raw, field=f"unit_prices.{key}")
        if price is not None and price < 0:
            raise OptionsInputError(f"unit_prices.{key} is negative")
        prices[key] = price
    return prices


def build_capped_option(
    tariffs: Mapping[str, Any],
    tariff_id: str,
    *,
    cap: int | None = None,
    capped_type: str = CAPPED_TYPE,
) -> dict[str, Any] | None:
    """Derive an additive capped alternative from the bound tariff document.

    When ``cap`` is omitted, reads ``type_caps[capped_type]`` from the tariffs
    document; returns ``None`` if ``type_caps`` disables the cap (empty or
    missing key when ``type_caps`` is explicitly configured).
    """
    if cap is None:
        caps = resolve_type_caps(tariffs)
        if not caps or capped_type not in caps:
            return None
        cap = caps[capped_type]

    blocks = tariffs.get("tariffs")
    block = blocks.get(tariff_id) if isinstance(blocks, Mapping) else None
    if not isinstance(block, Mapping):
        raise OptionsInputError(f"tariffs.{tariff_id} is missing")
    raw = block.get("quantities")
    if not isinstance(raw, Mapping) or any(key not in raw for key, _ in TYPE_ROWS):
        raise OptionsInputError(f"tariffs.{tariff_id}.quantities is incomplete")
    base = _quantities(block, tariff_id)
    capped = cap_quantities(base, cap, capped_type=capped_type)
    prices = _applied_prices(tariffs, block)
    original_cost = _cost(base, prices)
    if _decimal(block.get("total"), field=f"tariffs.{tariff_id}.total") != original_cost:
        raise OptionsInputError(f"tariffs.{tariff_id}.total disagrees with applied prices")
    lines = block.get("line_totals")
    if isinstance(lines, Mapping):
        for key, count in base.items():
            if lines.get(key) is not None:
                wanted = Decimal(0) if count == 0 else prices[key] * count
                if _decimal(lines[key], field=f"line_totals.{key}") != wanted:
                    raise OptionsInputError(f"line_totals.{key} disagrees with applied price")
    raw_target = block.get("target_amount")
    target = None if raw_target is None else _decimal(raw_target, field="target_amount")
    if target is not None and target < 0:
        raise OptionsInputError("target_amount is negative")
    capped_cost = _cost(capped, prices)
    binding = base[capped_type] > cap
    weights = receiver_weights(tariffs, prices)
    room = Decimal(0) if target is None else target - capped_cost
    if binding and room > 0:
        filled, spent, remainder = redistribute(
            capped, prices, weights, room, cap, capped_type=capped_type
        )
    else:
        filled, spent, remainder = dict(capped), Decimal(0), Decimal(0)
    variant = _alternative(filled, prices, target)
    variant["redistributed_amount"] = _plain(spent)
    variant["remainder_amount"] = _plain(remainder)
    variant["receivers"] = sorted(weights) if binding and room > 0 else []
    variant["received"] = _received(capped, filled, prices)
    return {
        "tariff_id": tariff_id,
        "capped_type": capped_type,
        "cap": cap,
        "cap_binding": binding,
        "target_amount": None if target is None else _plain(target),
        "original": _alternative(base, prices, target),
        "capped": _alternative(capped, prices, target),
        "variant": variant,
        "freed_amount": _plain(original_cost - capped_cost),
    }
