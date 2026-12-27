"""Static collection vocabulary and row limits.

Values are re-exported by ``linkscope.modules.collect`` for compatibility.  The
facade passes its current bindings to the engine at call time, so replacing a
public limit in an offline test keeps the legacy behaviour.
"""

from __future__ import annotations

from linkscope.constants import (
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
    SOLD_LINK_TYPES as PRODUCT_SOLD_LINK_TYPES,
)
from linkscope.pipeline.status import DiagnosticCode

SCHEMA_VERSION = "1.0.0"

ORGANIC_KEYWORDS_LIMIT = MVP_ORGANIC_KEYWORDS_LIMIT
ORGANIC_COMPETITORS_LIMIT = 20
BACKLINK_SAMPLE_LIMIT = MVP_CLASSIFICATION_SAMPLE_LIMIT
ANCHORS_LIMIT = 250
TOP_PAGES_LIMIT = MVP_TOP_PAGES_LIMIT

AHREFS_LINK_TYPES = {
    "redirect", "frame", "text", "form", "canonical", "alternate", "rss", "image"
}
# Keep the historical mutable facade value while sharing the product vocabulary.
SOLD_LINK_TYPES = set(PRODUCT_SOLD_LINK_TYPES)
CURRENCIES = {"USD", "EUR", "GBP"}
VERTICALS = {"standard", "competitive", "high_competition"}
AGE_SOURCES = {"rdap", "wayback", "unknown"}
INDEX_SOURCES = {"google_cse", "serper", "unknown"}
STRUCTURE_SOURCES = {"sitemap", "menu_crawl", "none"}
SELECTION_MODES = {"client_list", "auto_visibility", "other_geo", "operator"}

RAW_DIAGNOSTIC_CODES = {
    DiagnosticCode.MISSING_DOMAIN_AGE.value,
    DiagnosticCode.MISSING_INDEXED_PAGES.value,
    DiagnosticCode.API_PARTIAL_DATA.value,
    DiagnosticCode.INSUFFICIENT_COMPETITORS.value,
    DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value,
}

PRICE_GEO_ALIASES = {
    "tier1": "tier1",
    "tier2": "tier2",
    "emerging": "emerging",
}
CURRENCY_ALIASES = {
    "usd": "USD", "$": "USD",
    "eur": "EUR", "€": "EUR",
    "gbp": "GBP", "£": "GBP",
}
VERTICAL_ALIASES = {
    "standard": "standard",
    "competitive": "competitive",
    "high_competition": "high_competition",
}

MISSING = object()
INVALID_URL_SCHEMES = frozenset({"javascript", "data", "file"})
INCOMPLETE_HTTP = {429, 500, 502, 503, 504}
CREDENTIAL_HTTP = {401, 403}

FAILURE_EMPTY_URL = "empty_url"
FAILURE_PREFLIGHT = "preflight"
FAILURE_CREDENTIALS = "credentials"
FAILURE_RATE_LIMIT = "rate_limit"
FAILURE_INCOMPLETE = "incomplete"
