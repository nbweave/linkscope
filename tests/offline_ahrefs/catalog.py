"""Compatibility re-export; the runtime catalogue lives in linkscope.sources."""

from linkscope.sources.fixture_catalog import (
    AHREFS_API_BASE,
    CASES,
    COLLECTOR_ENDPOINTS,
    COMPETITOR_N_MAX,
    COMPETITOR_N_MIN,
    DUMMY_API_KEY,
    ENDPOINTS,
    FIXTURES_DIR,
    STANDARD_ROW_CAP,
    TZ_ONLY_ENDPOINTS,
    Endpoint,
    fixture_path,
    list_fixture_files,
    load_fixture,
    load_json,
)

__all__ = [
    "AHREFS_API_BASE",
    "CASES",
    "COLLECTOR_ENDPOINTS",
    "COMPETITOR_N_MAX",
    "COMPETITOR_N_MIN",
    "DUMMY_API_KEY",
    "ENDPOINTS",
    "FIXTURES_DIR",
    "STANDARD_ROW_CAP",
    "TZ_ONLY_ENDPOINTS",
    "Endpoint",
    "fixture_path",
    "list_fixture_files",
    "load_fixture",
    "load_json",
]
