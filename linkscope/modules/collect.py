# -*- coding: utf-8 -*-
"""Stable facade for module 1 collection (TZ 3.1-3.2, 4.1-4.5, 5.1).

Implementation lives in :mod:`linkscope.collect`.  This module deliberately has
no ``__all__``: the original module had none, so its non-private import
surface, including selected source types, remains available to old callers.
"""

from __future__ import annotations

# Keep the historical non-private module bindings available.  Besides direct
# callers, this preserves ``from linkscope.modules.collect import *`` behavior.
import json as json
import math as math
import uuid as uuid
from dataclasses import dataclass as dataclass, field as field
from datetime import date, datetime, timedelta as timedelta, timezone as timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit as urlsplit

from linkscope.budget.gate import evaluate_collect_preflight, evaluate_preflight
from linkscope.collect import approval as _approval
from linkscope.collect import engine as _engine
from linkscope.collect.engine import (
    AGE_SOURCES as AGE_SOURCES,
    AHREFS_LINK_TYPES as AHREFS_LINK_TYPES,
    ANCHORS_LIMIT as ANCHORS_LIMIT,
    BACKLINK_SAMPLE_LIMIT as BACKLINK_SAMPLE_LIMIT,
    CURRENCIES as CURRENCIES,
    FAILURE_CREDENTIALS as FAILURE_CREDENTIALS,
    FAILURE_EMPTY_URL as FAILURE_EMPTY_URL,
    FAILURE_INCOMPLETE as FAILURE_INCOMPLETE,
    FAILURE_PREFLIGHT as FAILURE_PREFLIGHT,
    FAILURE_RATE_LIMIT as FAILURE_RATE_LIMIT,
    INDEX_SOURCES as INDEX_SOURCES,
    ORGANIC_COMPETITORS_LIMIT as ORGANIC_COMPETITORS_LIMIT,
    ORGANIC_KEYWORDS_LIMIT as ORGANIC_KEYWORDS_LIMIT,
    SCHEMA_VERSION as SCHEMA_VERSION,
    SELECTION_MODES as SELECTION_MODES,
    SOLD_LINK_TYPES as SOLD_LINK_TYPES,
    STRUCTURE_SOURCES as STRUCTURE_SOURCES,
    TOP_PAGES_LIMIT as TOP_PAGES_LIMIT,
    VERTICALS as VERTICALS,
    CollectError as CollectError,
    CollectIncompleteError as CollectIncompleteError,
    CollectResult as CollectResult,
    CollectSourceError as CollectSourceError,
    is_empty_or_invalid_url as is_empty_or_invalid_url,
    resolve_source as resolve_source,
    split_host as split_host,
)
from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.modules.rdap import lookup_domain_age
from linkscope.modules.structure import discover_structure
from linkscope.pipeline.status import DiagnosticCode as DiagnosticCode, ResultStatus as ResultStatus
from linkscope.sources.base import (
    CLASSIFICATION_FIELDS as CLASSIFICATION_FIELDS,
    AnchorRow as AnchorRow,
    ClassificationBacklink as ClassificationBacklink,
    DofollowSample as DofollowSample,
    HomepageUrlRating as HomepageUrlRating,
    MetricSource as MetricSource,
    OrganicCompetitor as OrganicCompetitor,
    OrganicKeyword as OrganicKeyword,
    PreflightRefused as PreflightRefused,
    SourceHttpError as SourceHttpError,
    SourceTimeout as SourceTimeout,
    TopPage as TopPage,
    build_dofollow_sample,
    normalize_host,
)
from linkscope.sources.fixture import FixtureSource


def _runtime_bindings() -> dict[str, Any]:
    """Return the public knobs that legacy single-module calls could replace."""
    return {
        "SCHEMA_VERSION": SCHEMA_VERSION,
        "ORGANIC_KEYWORDS_LIMIT": ORGANIC_KEYWORDS_LIMIT,
        "ORGANIC_COMPETITORS_LIMIT": ORGANIC_COMPETITORS_LIMIT,
        "BACKLINK_SAMPLE_LIMIT": BACKLINK_SAMPLE_LIMIT,
        "ANCHORS_LIMIT": ANCHORS_LIMIT,
        "TOP_PAGES_LIMIT": TOP_PAGES_LIMIT,
        "AHREFS_LINK_TYPES": AHREFS_LINK_TYPES,
        "SOLD_LINK_TYPES": SOLD_LINK_TYPES,
        "CURRENCIES": CURRENCIES,
        "VERTICALS": VERTICALS,
        "AGE_SOURCES": AGE_SOURCES,
        "INDEX_SOURCES": INDEX_SOURCES,
        "STRUCTURE_SOURCES": STRUCTURE_SOURCES,
        "SELECTION_MODES": SELECTION_MODES,
        "MAX_COMPETITORS": MAX_COMPETITORS,
        "MIN_COMPETITORS": MIN_COMPETITORS,
        "evaluate_collect_preflight": evaluate_collect_preflight,
        "evaluate_preflight": evaluate_preflight,
        "lookup_domain_age": lookup_domain_age,
        "discover_structure": discover_structure,
        "FixtureSource": FixtureSource,
        "MetricSource": MetricSource,
        "CLASSIFICATION_FIELDS": CLASSIFICATION_FIELDS,
        "normalize_host": normalize_host,
        "build_dofollow_sample": build_dofollow_sample,
        "resolve_source": resolve_source,
        "is_empty_or_invalid_url": is_empty_or_invalid_url,
        "split_host": split_host,
    }


def collect(
    domain: str,
    competitors: Sequence[str] | None = None,
    settings: Mapping[str, Any] | None = None,
    *,
    source: Any = None,
    out_path: str | Path | None = None,
    run_id: str | None = None,
    ahrefs_date: date | str | None = None,
    domain_ages: Mapping[str, Any] | None = None,
    indexed_pages: Mapping[str, Any] | None = None,
    site_structure: Any = None,
    n_select: int | None = None,
    now: datetime | None = None,
) -> CollectResult:
    """Collect raw.json through the unchanged public module-1 contract."""
    _engine._bind_facade_runtime(_runtime_bindings())
    return _approval.collect_with_approval_gate(
        domain,
        competitors,
        settings,
        source=source,
        out_path=out_path,
        run_id=run_id,
        ahrefs_date=ahrefs_date,
        domain_ages=domain_ages,
        indexed_pages=indexed_pages,
        site_structure=site_structure,
        n_select=n_select,
        now=now,
    )
