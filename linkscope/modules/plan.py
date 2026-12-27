# -*- coding: utf-8 -*-
"""Stable public facade for pipeline module 6: first-month plan.

Implementation details live in :mod:`linkscope.plan`. Existing imports and
function signatures stay here so internal refactors do not leak into
callers. Pipeline and pagecheck also import underscore helpers from this
module; those names remain re-exported.

The default article and anchor policy follows the owner's 2026-10-07 choice.
Historical imports remain available, including the superseded cap constant.
"""

from linkscope.plan.constants import (
    ANCHOR_BANDS,
    ANCHOR_CLASSES,
    DEFAULT_MAX_PAGES,
    DEFAULT_HOMEPAGE_SHARE_HIGH,
    DEFAULT_HOMEPAGE_SHARE_LOW,
    DEFENCE_WEIGHT_FACTOR,
    EXACT_PER_PAGE_CAP,
    FAST_WIN_HI,
    HOMEPAGE_BACKLINKS_THRESHOLD,
    REFERENCE_ANCHOR_MIX_PERCENT,
    SCHEMA_VERSION,
    SOLD_TYPES,
    STRATEGY_PAGES_MAX,
    STRATEGY_PAGES_MIN,
    TARIFF_ALIASES,
    TARIFF_IDS,
    TOP_DEFENCE_HI,
    TYPE_ALIASES,
    ZONE_HI,
    ZONE_LO,
)
from linkscope.plan.engine import build_plan
# Additive 2026-10-16 entry point for the tariffs stage; a direct attribute,
# not part of the historical star-import surface.
from linkscope.plan.engine import article_query_available as article_query_available
from linkscope.plan.inputs import (
    _extract_keywords as _extract_keywords,
    _extract_structure_urls as _extract_structure_urls,
    _homepage_and_domain as _homepage_and_domain,
    _merge_settings as _merge_settings,
)
from linkscope.plan.month import homepage_share, normalise_anchor_mix
from linkscope.plan.models import AnchorMix, KeywordHit, PageCheck, SelectedPage
from linkscope.plan.pages import proximity_to_top, zone_potential
from linkscope.plan.support import _norm_url as _norm_url
from linkscope.pipeline.status import DiagnosticCode

__all__ = [
    "ANCHOR_BANDS",
    "ANCHOR_CLASSES",
    "AnchorMix",
    "DEFAULT_MAX_PAGES",
    "DEFAULT_HOMEPAGE_SHARE_HIGH",
    "DEFAULT_HOMEPAGE_SHARE_LOW",
    "DEFENCE_WEIGHT_FACTOR",
    "DiagnosticCode",
    "EXACT_PER_PAGE_CAP",
    "FAST_WIN_HI",
    "HOMEPAGE_BACKLINKS_THRESHOLD",
    "KeywordHit",
    "PageCheck",
    "REFERENCE_ANCHOR_MIX_PERCENT",
    "SCHEMA_VERSION",
    "SOLD_TYPES",
    "STRATEGY_PAGES_MAX",
    "STRATEGY_PAGES_MIN",
    "SelectedPage",
    "TARIFF_ALIASES",
    "TARIFF_IDS",
    "TOP_DEFENCE_HI",
    "TYPE_ALIASES",
    "ZONE_HI",
    "ZONE_LO",
    "build_plan",
    "homepage_share",
    "normalise_anchor_mix",
    "proximity_to_top",
    "zone_potential",
]
