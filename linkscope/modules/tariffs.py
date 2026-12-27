"""Stable facade for configurable tariff budgeting and basket assembly.

Implementation details live in :mod:`linkscope.tariffs`. Existing imports,
signatures and monkeypatch points stay here while settings, volume math,
targets, assembly adaptation and serialization evolve independently.
"""

# ruff: noqa: F401 - direct re-exports are the compatibility contract.

from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.tariffs.assembly import (
    EXAMPLE_NONSPAM_SHARES,
    TARIFF_MIX_DEVIATES,
    TARIFF_MONOTONICITY_BROKEN,
    Basket,
    Geo,
    StrongCompetitorPolicy,
    TariffSet,
    Vertical,
    VerticalRequiredError,
    assemble_basket,
    assemble_tariffs,
    geo_floor,
    parse_geo,
    parse_vertical,
    price_list,
)
from linkscope.tariffs.constants import (
    ASSEMBLY_TO_SCHEMA,
    DEFAULT_HORIZON,
    DEFAULT_K,
    GEO_TO_PRICE_GEO,
    GROWTH_KEYS_ALL,
    GROWTH_KEYS_NON_SPAM,
    G_BASIS_ALL,
    G_BASIS_AUTO,
    G_BASIS_NON_SPAM,
    HEAVY_VERTICALS,
    HEAVY_VERTICAL_HORIZON,
    MONTHS,
    NATURE_CAP_RATE,
    ONE,
    PRICE_GEO_TO_GEO,
    RD_KEYS_ALL,
    RD_KEYS_NON_SPAM,
    SCHEMA_DIAGNOSTIC_CODES,
    SCHEMA_TO_ASSEMBLY,
    SCHEMA_VERSION,
    TARIFF_TO_SCHEMA,
    THREE,
    TWO,
    ZERO,
)
from linkscope.tariffs.engine import compute_tariffs
from linkscope.tariffs.inputs import min_only_analysis
from linkscope.tariffs.models import (
    CurrencyMismatchError,
    Diagnostic,
    MoneyTargets,
    TariffResult,
    TariffSettings,
    TariffsInputError,
    Volume,
)
from linkscope.tariffs.prices import CURRENCY, TYPE_KEYS, PricesError
from linkscope.tariffs.profiles import (
    DEFAULT_PROFILE,
    PRESET_PROFILES,
    PricingTable,
    TierMetadata,
    TierProfile,
    TierProfileError,
    TierSpec,
    VolumePolicy,
    load_tier_profile,
    profile_sha256,
    tier_metadata,
)
from linkscope.tariffs.settings import (
    dataclass_replace_k,
    dataclass_replace_shares,
    parse_settings,
    requested_horizon,
)
from linkscope.tariffs.volume import compute_volume

__all__ = [
    "DEFAULT_K",
    "DEFAULT_PROFILE",
    "HEAVY_VERTICAL_HORIZON",
    "NATURE_CAP_RATE",
    "PRESET_PROFILES",
    "CurrencyMismatchError",
    "Diagnostic",
    "MoneyTargets",
    "PricesError",
    "PricingTable",
    "TariffResult",
    "TariffSettings",
    "TariffsInputError",
    "TierMetadata",
    "TierProfile",
    "TierProfileError",
    "TierSpec",
    "VerticalRequiredError",
    "Volume",
    "VolumePolicy",
    "compute_tariffs",
    "compute_volume",
    "load_tier_profile",
    "min_only_analysis",
    "parse_settings",
    "profile_sha256",
    "requested_horizon",
    "tier_metadata",
]
