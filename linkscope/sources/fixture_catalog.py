# -*- coding: utf-8 -*-
"""Recorded Ahrefs fixture catalogue shared by runtime fixture and tests.

The catalogue is production-side so :class:`FixtureSource` never imports the
test package.  Recorded JSON bodies remain test data and are read-only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

AHREFS_API_BASE = "https://api.ahrefs.com"
STANDARD_ROW_CAP = 250
COMPETITOR_N_MIN = 3
COMPETITOR_N_MAX = 6
DUMMY_API_KEY = "test-not-a-real-key"

FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "tests" / "offline_ahrefs" / "fixtures"
)


@dataclass(frozen=True, slots=True)
class Endpoint:
    name: str
    path: str
    wrapper: str
    collector: bool
    list_field: str | None
    required_fields: tuple[str, ...]
    doc: str


def _se(name: str) -> str:
    return f"/v3/site-explorer/{name}"


ENDPOINTS: dict[str, Endpoint] = {
    "backlinks-stats": Endpoint(
        "backlinks-stats", _se("backlinks-stats"), "metrics", True, None,
        ("live", "live_refdomains"),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-backlinks-stats",
    ),
    "domain-rating": Endpoint(
        "domain-rating", _se("domain-rating"), "domain_rating", True, None,
        ("domain_rating",),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-domain-rating",
    ),
    "refdomains": Endpoint(
        "refdomains", _se("refdomains"), "refdomains", False, "refdomains",
        ("domain",),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-refdomains",
    ),
    "all-backlinks": Endpoint(
        "all-backlinks", _se("all-backlinks"), "backlinks", True, "backlinks",
        ("is_dofollow",),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-all-backlinks",
    ),
    "anchors": Endpoint(
        "anchors", _se("anchors"), "anchors", False, "anchors", ("anchor",),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-anchors",
    ),
    "broken-backlinks": Endpoint(
        "broken-backlinks", _se("broken-backlinks"), "backlinks", False,
        "backlinks", ("url_from", "url_to"),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-broken-backlinks",
    ),
    "metrics": Endpoint(
        "metrics", _se("metrics"), "metrics", True, None,
        ("org_traffic", "org_keywords"),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-metrics",
    ),
    "organic-keywords": Endpoint(
        "organic-keywords", _se("organic-keywords"), "keywords", True,
        "keywords",
        (
            "keyword", "best_position", "best_position_url", "volume",
            "sum_traffic", "is_branded",
        ),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-organic-keywords",
    ),
    "organic-competitors": Endpoint(
        "organic-competitors", _se("organic-competitors"), "competitors", True,
        "competitors",
        ("competitor_domain", "keywords_common", "domain_rating", "traffic"),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-organic-competitors",
    ),
    "top-pages": Endpoint(
        "top-pages", _se("top-pages"), "pages", True, "pages", ("url", "ur"),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-top-pages",
    ),
    "url-rating-history": Endpoint(
        "url-rating-history", _se("url-rating-history"), "url_ratings", True,
        "url_ratings", ("date", "url_rating"),
        "https://docs.ahrefs.com/en/api/reference/site-explorer/get-url-rating-history",
    ),
    "limits-and-usage": Endpoint(
        "limits-and-usage", "/v3/subscription-info/limits-and-usage",
        "limits_and_usage", False, None,
        ("units_limit_workspace", "units_usage_workspace", "usage_reset_date"),
        "https://docs.ahrefs.com/en/api/reference/subscription-info/get-limits-and-usage",
    ),
}

COLLECTOR_ENDPOINTS: tuple[str, ...] = tuple(
    name for name, endpoint in ENDPOINTS.items() if endpoint.collector
)
TZ_ONLY_ENDPOINTS: tuple[str, ...] = tuple(
    name for name, endpoint in ENDPOINTS.items() if not endpoint.collector
)
CASES: tuple[str, ...] = (
    "healthy", "partial", "empty", "rate_limited", "error_401", "error_500",
    "timeout",
)


def fixture_path(case: str, name: str) -> Path:
    if case in {"rate_limited", "error_401", "error_500"}:
        code = {"rate_limited": "429", "error_401": "401", "error_500": "500"}[
            case
        ]
        return FIXTURES_DIR / "errors" / f"http-{code}.json"
    return FIXTURES_DIR / case / f"{name}.json"


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def load_fixture(case: str, name: str) -> Any:
    path = fixture_path(case, name)
    if not path.is_file():
        raise FileNotFoundError(f"missing Ahrefs fixture: {path}")
    return load_json(path)


def list_fixture_files(case: str) -> Mapping[str, Path]:
    folder = FIXTURES_DIR / case
    found = {
        name: folder / f"{name}.json"
        for name in ENDPOINTS
        if (folder / f"{name}.json").is_file()
    }
    extra = folder / "backlinks-stats-year-ago.json"
    if extra.is_file():
        found["backlinks-stats-year-ago"] = extra
    exact_non_spam = folder / "exact-non-spam-refdomains.json"
    if exact_non_spam.is_file():
        found["exact-non-spam-refdomains"] = exact_non_spam
    return found
