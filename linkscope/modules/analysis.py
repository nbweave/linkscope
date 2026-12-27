# -*- coding: utf-8 -*-
"""Stable public facade for pipeline module 3: competitor analysis.

Implementation details live in :mod:`linkscope.analysis`. Existing imports and
function signatures stay here so internal refactors do not leak into callers.

Must not: invent metrics, fit numbers to the workbook, call APIs, write
site_trust, or treat workbook_average() as the primary comparison algorithm.
"""

from linkscope.analysis.constants import (
    ANOMALY_FACTOR,
    ANOMALY_LEVEL_KEYS,
    AVERAGED_SCHEMA,
    DEFAULT_DR_BUCKETS,
    FIXTURE_TO_SCHEMA,
    FIXTURE_TYPE_KEYS,
    GROWTH_SCHEMA,
    OTHER_SHARE_THRESHOLD,
    SCHEMA_CATEGORIES,
    SCHEMA_TO_FIXTURE,
    SCHEMA_VERSION,
    THIRTEEN_FIXTURE,
    THIRTEEN_SCHEMA,
    WORKBOOK_DROPPED_COMPETITORS,
)
from linkscope.analysis.engine import analyze
from linkscope.analysis.models import (
    AnalysisResult,
    NegativeGrowthMode,
    ZeroCompetitorMeanError,
    workbook_average,
)

__all__ = [
    "ANOMALY_FACTOR",
    "ANOMALY_LEVEL_KEYS",
    "AVERAGED_SCHEMA",
    "AnalysisResult",
    "DEFAULT_DR_BUCKETS",
    "FIXTURE_TO_SCHEMA",
    "FIXTURE_TYPE_KEYS",
    "GROWTH_SCHEMA",
    "NegativeGrowthMode",
    "OTHER_SHARE_THRESHOLD",
    "SCHEMA_CATEGORIES",
    "SCHEMA_TO_FIXTURE",
    "SCHEMA_VERSION",
    "THIRTEEN_FIXTURE",
    "THIRTEEN_SCHEMA",
    "WORKBOOK_DROPPED_COMPETITORS",
    "ZeroCompetitorMeanError",
    "analyze",
    "workbook_average",
]
