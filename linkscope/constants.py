"""Shared product constants. N is a range, not a baked-in triple.

Public: MIN_COMPETITORS=3, MAX_COMPETITORS=6, SOLD_LINK_TYPES, PRICE_GEO_CANON,
  canon_price_geo(value) -> tier1 | tier2 | emerging
  input:  market region key (tier1 / tier2 / emerging)
  output: canonical market id used by pricing tables and schemas

Must not: assume N=3, add a fourth default market, or invent aliases the runner
and forms do not accept. Do not store prices or Ahrefs units here.
"""

from __future__ import annotations

from typing import Any, Mapping

MIN_COMPETITORS = 3
MAX_COMPETITORS = 6
MVP_CLASSIFICATION_SAMPLE_LIMIT = 100
MVP_TOP_PAGES_LIMIT = 25
MVP_ORGANIC_KEYWORDS_LIMIT = 25
SOLD_LINK_TYPES = frozenset(
    {"crowd", "articles", "submits", "regional_directory", "homepage", "pbn"}
)

# tariffs.json 1.2.0 optional record of a sold type that the tariffs withheld
# from every basket although its resolved share was positive. Articles are not
# purchased when no selected plan page has an eligible measured own-page query;
# their budget share is redistributed across the remaining types.
PURCHASE_ADJUSTMENTS_FIELD = "purchase_adjustments"
NO_ELIGIBLE_MEASURED_QUERY = "no_eligible_measured_query"

# Canonical built-in markets. Custom profiles may declare additional market keys.
PRICE_GEO_CANON: dict[str, str] = {
    "tier1": "tier1",
    "tier2": "tier2",
    "emerging": "emerging",
}


def canon_price_geo(value: str | None) -> str:
    """Normalize a price geo to tier1 / tier2 / emerging."""
    if value is None:
        raise ValueError("price_geo is required")
    key = str(value).strip().lower()
    if key not in PRICE_GEO_CANON:
        raise ValueError(f"unknown price_geo {value!r}")
    return PRICE_GEO_CANON[key]


def withheld_purchase_types(tariffs: Mapping[str, Any]) -> dict[str, Any]:
    """Sold types a tariffs document withheld, mapped to the withheld share.

    A document without the optional record (every 1.0.0 / 1.1.0 document)
    withheld nothing. Unknown entries are ignored rather than guessed.
    """
    raw = tariffs.get(PURCHASE_ADJUSTMENTS_FIELD) if isinstance(tariffs, Mapping) else None
    if not isinstance(raw, list):
        return {}
    return {
        str(item["type"]): item.get("withheld_share")
        for item in raw
        if isinstance(item, Mapping) and item.get("type") in SOLD_LINK_TYPES
    }
