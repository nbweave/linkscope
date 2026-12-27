"""Shared constants for tariff settings, volume math and serialization."""

from __future__ import annotations

from decimal import Decimal

from linkscope.pipeline.status import DiagnosticCode
from linkscope.tariffs.assembly import Vertical

SCHEMA_VERSION = "1.2.0"

DEFAULT_K = Decimal("0.625")
NATURE_CAP_RATE = Decimal("0.15")
DEFAULT_HORIZON = 12
HEAVY_VERTICAL_HORIZON = 18
HEAVY_VERTICALS = frozenset({Vertical.HIGH_COMPETITION})

G_BASIS_ALL = "referring_domains"
G_BASIS_NON_SPAM = "referring_domains_non_spam"
G_BASIS_AUTO = "auto"

MONTHS = Decimal("12")
ZERO = Decimal("0")
ONE = Decimal("1")
TWO = Decimal("2")
THREE = Decimal("3")

ASSEMBLY_TO_SCHEMA = {
    "crowd": "crowd",
    "article": "articles",
    "submit": "submits",
    "catalog": "regional_directory",
    "main": "homepage",
    "pbn": "pbn",
}
SCHEMA_TO_ASSEMBLY = {
    "crowd": "crowd",
    "article": "article",
    "articles": "article",
    "submit": "submit",
    "submits": "submit",
    "catalog": "catalog",
    "regional_directory": "catalog",
    "main": "main",
    "homepage": "main",
    "pbn": "pbn",
}
GEO_TO_PRICE_GEO = {
    "tier1": "tier1",
    "tier2": "tier2",
    "emerging": "emerging",
}
PRICE_GEO_TO_GEO = {
    "tier1": "tier1",
    "tier2": "tier2",
    "emerging": "emerging",
}
TARIFF_TO_SCHEMA = {
    "starter": "starter",
    "standard": "standard",
    "growth": "growth",
    "scale": "scale",
}
SCHEMA_DIAGNOSTIC_CODES = frozenset(
    {
        DiagnosticCode.TARIFF_MIX_DEVIATES.value,
        DiagnosticCode.TARIFF_MONOTONICITY_BROKEN.value,
        DiagnosticCode.BUDGET_BELOW_MINIMUM.value,
        DiagnosticCode.HORIZON_UNREACHABLE.value,
        DiagnosticCode.RETENTION_CAP_APPLIED.value,
        DiagnosticCode.API_PARTIAL_DATA.value,
    }
)

RD_KEYS_ALL = ("referring_domains",)
RD_KEYS_NON_SPAM = ("referring_domains_non_spam",)
GROWTH_KEYS_ALL = (
    "referring_domains_growth_year",
    "referring_domains_growth",
    "donors_growth_year",
)
GROWTH_KEYS_NON_SPAM = (
    "referring_domains_non_spam_growth_year",
    "referring_domains_growth_non_spam",
    "donors_growth_non_spam",
)
