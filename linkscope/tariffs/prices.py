"""Synthetic benchmark price list and fallback non-spam share mix.

Public: BASE_PRICES, OUTREACH_PRICES, MIN_BUDGET, CURRENCY,
  EXAMPLE_NONSPAM_SHARES, cheapest_type(prices) -> str
"""

from __future__ import annotations

from decimal import Decimal
from typing import Mapping

from linkscope.tariffs.profiles import DEFAULT_FALLBACK_SHARES, DEFAULT_PROFILE

TYPE_KEYS: tuple[str, ...] = (
    "crowd",
    "article",
    "submit",
    "main",
    "pbn",
    "catalog",
)

EXAMPLE_NONSPAM_RAW: dict[str, Decimal] = dict(DEFAULT_FALLBACK_SHARES)

_RAW_SUM = sum(EXAMPLE_NONSPAM_RAW.values())
EXAMPLE_NONSPAM_SHARES: dict[str, Decimal] = {
    key: value / _RAW_SUM for key, value in EXAMPLE_NONSPAM_RAW.items()
}

BASE_PRICES: dict[str, dict[str, Decimal]] = {
    market: dict(table.unit_prices)
    for market, table in DEFAULT_PROFILE.markets.items()
}

OUTREACH_PRICES: dict[str, dict[str, Decimal]] = {
    market: dict(table.outreach_by_vertical)
    for market, table in DEFAULT_PROFILE.markets.items()
}

MIN_BUDGET: dict[str, Decimal] = {
    market: table.min_budget
    for market, table in DEFAULT_PROFILE.markets.items()
}

CURRENCY: dict[str, str] = {
    market: table.currency
    for market, table in DEFAULT_PROFILE.markets.items()
}

GEO_ALIASES: dict[str, str] = dict(DEFAULT_PROFILE.market_aliases)

VERTICAL_ALIASES: dict[str, str] = {
    "standard": "standard",
    "competitive": "competitive",
    "high_competition": "high_competition",
}

HOMEPAGE_USES_OUTREACH = True


class PricesError(ValueError):
    """Price list has no positive entry; cheapest type is undefined."""


def cheapest_type(prices: Mapping[str, Decimal]) -> str:
    """Return the lowest-priced link type from a positive price map."""
    priced = {key: value for key, value in prices.items() if value > 0}
    if not priced:
        raise PricesError("price list has no positive prices")
    return min(priced, key=lambda key: (priced[key], key))
