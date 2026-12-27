# -*- coding: utf-8 -*-
"""Metric keys, buckets and fixture/schema aliases for analysis.

These names remain importable from ``linkscope.modules.analysis``. Values must
stay identical to the previous single-file module.
"""

from __future__ import annotations

SCHEMA_VERSION = "1.0.0"
# Default anomaly threshold for level metrics (flags levels only, not yearly deltas).
ANOMALY_FACTOR = 5.0
ANOMALY_LEVEL_KEYS: tuple[str, ...] = (
    "backlinks",
    "referring_domains",
    "referring_domains_non_spam",
    "url_rating",
    "domain_rating",
    "url_traffic",
    "keywords",
)
OTHER_SHARE_THRESHOLD = 0.20

# Default 10-point DR histogram buckets.
DEFAULT_DR_BUCKETS: tuple[tuple[float, float], ...] = tuple(
    (float(lo), float(lo + 10)) for lo in range(0, 100, 10)
)

# Optional reference exclusion list for historical workbook parity tests.
WORKBOOK_DROPPED_COMPETITORS: tuple[str, ...] = ()

THIRTEEN_SCHEMA: tuple[str, ...] = (
    "backlinks",
    "referring_domains",
    "referring_domains_non_spam",
    "url_rating",
    "domain_rating",
    "url_traffic",
    "keywords",
    "dofollow_nofollow",
    "links_growth_year",
    "referring_domains_growth_year",
    "referring_domains_non_spam_growth_year",
    "dynamics_f",
    "dynamics_f_non_spam",
)

THIRTEEN_FIXTURE: tuple[str, ...] = (
    "backlinks",
    "referring_domains",
    "referring_domains_non_spam",
    "url_rating",
    "domain_rating",
    "url_traffic",
    "keywords",
    "dofollow_nofollow",
    "links_growth",
    "referring_domains_growth",
    "referring_domains_growth_non_spam",
    "dinamika_f",
    "dinamika_f_non_spam",
)

SCHEMA_TO_FIXTURE = dict(zip(THIRTEEN_SCHEMA, THIRTEEN_FIXTURE))
FIXTURE_TO_SCHEMA = dict(zip(THIRTEEN_FIXTURE, THIRTEEN_SCHEMA))

AVERAGED_SCHEMA: tuple[str, ...] = tuple(
    k for k in THIRTEEN_SCHEMA if k != "dofollow_nofollow"
)
GROWTH_SCHEMA: frozenset[str] = frozenset(
    {
        "links_growth_year",
        "referring_domains_growth_year",
        "referring_domains_non_spam_growth_year",
        "dynamics_f",
        "dynamics_f_non_spam",
    }
)

SCHEMA_CATEGORIES: tuple[str, ...] = (
    "crowd",
    "articles",
    "submits",
    "pbn",
    "web3",
    "regional_directory",
    "other",
)
FIXTURE_TYPE_KEYS: tuple[str, ...] = (
    "crowd",
    "article",
    "submit",
    "homepage",
    "pbn",
    "web3",
    "catalog",
    "spam",
)

# Workbook aggregates: homepage is a separate row. In the schema homepage is
# placement; without a per-donor category those rows fall into other.
_FIXTURE_CAT_TO_SCHEMA = {
    "crowd": "crowd",
    "article": "articles",
    "articles": "articles",
    "submit": "submits",
    "submits": "submits",
    "pbn": "pbn",
    "web3": "web3",
    "catalog": "regional_directory",
    "regional_directory": "regional_directory",
    "other": "other",
    "homepage": "other",
}
