"""Small parsing and numeric helpers shared by tariff internals."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from linkscope.tariffs.constants import ONE, PRICE_GEO_TO_GEO, TWO, ZERO
from linkscope.tariffs.models import TariffsInputError

# Below 2**46 a binary64 ULP stays smaller than one cent, so the existing
# JSON number serializer can round-trip every two-decimal amount.
MAX_SAFE_MONEY = Decimal("70368744177663.99")
TARIFF_TARGET_KEYS = ("starter", "standard", "growth", "scale")


def money_decimal_places(value: Decimal) -> int:
    """Count meaningful fractional digits without Decimal context operations."""
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent >= 0:
        return 0
    trailing_zeroes = 0
    for digit in reversed(value.as_tuple().digits):
        if digit != 0:
            break
        trailing_zeroes += 1
    return max(0, -exponent - trailing_zeroes)


def positive_money(value: Any, name: str) -> Decimal:
    """Parse one JSON-safe positive currency amount for every entry path."""
    if isinstance(value, bool):
        raise TariffsInputError(f"{name} must be a positive finite number")
    try:
        number = money(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise TariffsInputError(
            f"{name} must be a positive finite number"
        ) from exc
    if not number.is_finite() or number <= 0:
        raise TariffsInputError(f"{name} must be a positive finite number")
    if number > MAX_SAFE_MONEY:
        raise TariffsInputError(f"{name} is outside the supported monetary range")
    if money_decimal_places(number) > 2:
        raise TariffsInputError(f"{name} must have at most 2 decimal places")
    return number


def exact_tariff_targets(
    value: Any,
    *,
    tier_order: Sequence[str] | None = None,
) -> dict[str, Decimal] | None:
    """Parse an all-or-nothing operator target map for the active tier order."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TariffsInputError("tariff_targets must be an object")
    expected_keys = tuple(tier_order) if tier_order is not None else TARIFF_TARGET_KEYS
    if set(value) != set(expected_keys):
        raise TariffsInputError(
            f"tariff_targets must contain exactly {', '.join(expected_keys)}"
        )
    targets = {
        key: positive_money(value[key], f"tariff_targets.{key}")
        for key in expected_keys
    }
    if list(targets.values()) != sorted(targets.values()):
        raise TariffsInputError("tariff_targets must be non-decreasing")
    return targets


def budget_fields(value: Any) -> tuple[Any, str | None, str]:
    """Parse the shared monthly budget envelope without coercing its amount."""
    if value is None:
        return None, None, "month"
    if not isinstance(value, Mapping):
        return value, None, "month"
    if set(value) != {"amount", "currency", "period"}:
        raise TariffsInputError(
            "client_budget must contain exactly amount, currency, period"
        )
    amount = value.get("amount")
    if amount is None:
        raise TariffsInputError(
            "client_budget.amount must be a positive finite number"
        )
    currency = value.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        raise TariffsInputError("client_budget.currency is required")
    return amount, currency.strip(), str(value.get("period", "month"))


def as_number(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        if value.get("available") is False:
            return None
        return as_number(value.get("value"))
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        text = value.strip().replace(",", ".")
        if not text:
            return None
        return Decimal(text)
    if isinstance(value, float):
        return Decimal(str(value))
    return None


def first_metric(metrics: Mapping[str, Any], keys: Sequence[str]) -> Decimal | None:
    for key in keys:
        if key not in metrics:
            continue
        number = as_number(metrics[key])
        if number is not None:
            return number
    return None


def median(values: Sequence[Decimal]) -> Decimal:
    if not values:
        raise TariffsInputError("median of empty sequence")
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / TWO


def ceil_positive(value: Decimal) -> int:
    as_int = int(value)
    if Decimal(as_int) < value:
        return as_int + 1
    return max(as_int, 1)


def money(value: Decimal | int | float | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise TariffsInputError("boolean is not a money value")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        return Decimal(value.strip().replace(",", "."))
    return Decimal(str(value))


def optional_money(value: Any) -> Decimal | None:
    if value is None:
        return None
    return as_number(value)


def require_k(k: Decimal) -> None:
    if k <= ZERO or k > ONE:
        raise TariffsInputError(f"k must be in (0, 1], got {k}")


def geo_from_mapping(settings: Mapping[str, Any]) -> str | None:
    if "geo" in settings and settings["geo"] is not None:
        raw = str(settings["geo"])
        return PRICE_GEO_TO_GEO.get(raw, raw)
    geography = settings.get("geography")
    if isinstance(geography, Mapping) and geography.get("price_geo"):
        price_geo = str(geography["price_geo"])
        return PRICE_GEO_TO_GEO.get(price_geo, price_geo)
    if settings.get("price_geo"):
        price_geo = str(settings["price_geo"])
        return PRICE_GEO_TO_GEO.get(price_geo, price_geo)
    return None


def budget_from_mapping(
    settings: Mapping[str, Any],
) -> tuple[Decimal | None, str | None, str]:
    raw = settings.get("client_budget")
    if raw is None:
        if "budget" in settings and settings["budget"] is not None:
            return money(settings["budget"]), None, "month"
        return None, None, "month"
    amount, currency, period = budget_fields(raw)
    return (
        None if amount is None else money(amount),
        None if currency is None else currency.upper(),
        period,
    )


def json_number(value: Decimal) -> int | float:
    integral = value.to_integral_value()
    if value == integral:
        return int(integral)
    return float(value)
