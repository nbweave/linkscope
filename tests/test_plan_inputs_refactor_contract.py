# -*- coding: utf-8 -*-
"""Contract and characterization tests for linkscope/plan/inputs.py refactoring."""

from __future__ import annotations

from linkscope.plan.inputs import _extract_backlinks, _settings_snapshot


def test_extract_backlinks_precedence_ladder() -> None:
    """Verifies strict 5-source precedence ladder: 1 > 2 > 3 > 4 > 5."""
    domain = "example.com"
    # Source 5: raw.domains
    raw5 = {"client": {"domain": domain}, "domains": {domain: {"backlinks": 50}}}
    assert _extract_backlinks(raw5, None) == 50

    # Source 4: raw.backlinks beats Source 5
    raw4 = {**raw5, "backlinks": 40}
    assert _extract_backlinks(raw4, None) == 40

    # Source 3: raw.client.metrics beats Source 4
    raw3 = {**raw4, "client": {"domain": domain, "metrics": {"backlinks": 30}}}
    assert _extract_backlinks(raw3, None) == 30

    # Source 2: analysis.metrics beats Source 3
    an2 = {"client": domain, "metrics": {domain: {"backlinks": 20}}}
    assert _extract_backlinks(raw3, an2) == 20

    # Source 1: analysis.client.metrics beats Source 2
    an1 = {"client": {"domain": domain, "metrics": {"backlinks": 10}}, "metrics": an2["metrics"]}
    assert _extract_backlinks(raw3, an1) == 10


def test_extract_backlinks_coercion_and_rejection() -> None:
    """Verifies coercion via _as_int: booleans and invalid types rejected, wrappers unwrapped."""
    # Booleans rejected (must not coerce True/False to 1/0)
    assert _extract_backlinks({"backlinks": True}, None) is None
    assert _extract_backlinks({"backlinks": False}, None) is None

    # Unavailable wrapper skipped to next valid source
    an = {"client": {"metrics": {"backlinks": {"value": 100, "available": False}}}}
    assert _extract_backlinks({"backlinks": 42}, an) == 42

    # Available wrapper accepted
    assert _extract_backlinks({"backlinks": {"value": 77, "available": True}}, None) == 77
    assert _extract_backlinks({"backlinks": {"value": "88"}}, None) == 88

    # Strings and numeric coercion
    assert _extract_backlinks({"backlinks": "123"}, None) == 123
    assert _extract_backlinks({"backlinks": "  50  "}, None) == 50
    assert _extract_backlinks({"backlinks": "invalid"}, None) is None
    assert _extract_backlinks({"backlinks": 0}, None) == 0
    assert _extract_backlinks({"backlinks": -5}, None) == -5
    assert _extract_backlinks({}, None) is None


def test_settings_snapshot_key_order_and_geography() -> None:
    """Verifies strict key ordering, canon_price_geo, and geography subkey whitelisting."""
    settings = {
        "geography": {
            "price_geo": " tier1 ",
            "country_code": "US",
            "region": "CA",
            "language_code": "en",
            "extraneous_key": "strip_me",
        },
        "currency": "USD",
        "vertical": "standard",
        "max_pages_in_plan": 10,
        "excluded_link_types": ["article"],
        "languages": ["en"],
        "priority_pages": ["https://example.com/p1"],
    }
    snapshot = _settings_snapshot(
        settings,
        max_pages=5,
        client_homepage_url="https://example.com/",
    )

    # Strict top-level key order
    expected_keys = [
        "geography",
        "client_homepage_url",
        "currency",
        "vertical",
        "max_pages_in_plan",
        "excluded_link_types",
        "languages",
        "priority_pages",
    ]
    assert list(snapshot.keys()) == expected_keys

    # Geography canonicalization & subkey whitelisting
    assert snapshot["geography"] == {
        "price_geo": "tier1",
        "country_code": "US",
        "region": "CA",
        "language_code": "en",
    }
    assert "extraneous_key" not in snapshot["geography"]


def test_settings_snapshot_whitelists_and_overrides() -> None:
    """Verifies currency/vertical whitelists, max_pages overrides, aliases, and list copies."""
    base_geo = {"geography": {"price_geo": "emerging", "country_code": "RU"}}

    # Currency accepts any ISO-4217 3-letter code; invalid codes are ignored
    s_bad_ccy = {**base_geo, "currency": "EURO"}
    assert "currency" not in _settings_snapshot(s_bad_ccy, max_pages=None, client_homepage_url=None)
    s_eur = {**base_geo, "currency": "EUR"}
    assert _settings_snapshot(s_eur, max_pages=None, client_homepage_url=None)["currency"] == "EUR"
    s_gbp = {**base_geo, "currency": "GBP"}
    assert _settings_snapshot(s_gbp, max_pages=None, client_homepage_url=None)["currency"] == "GBP"

    # Vertical accepts any non-empty vertical slug; blank values are ignored
    s_blank_v = {**base_geo, "vertical": "   "}
    assert "vertical" not in _settings_snapshot(s_blank_v, max_pages=None, client_homepage_url=None)
    s_fin = {**base_geo, "vertical": "finance"}
    assert _settings_snapshot(s_fin, max_pages=None, client_homepage_url=None)["vertical"] == "finance"
    s_cry = {**base_geo, "vertical": "competitive"}
    assert _settings_snapshot(s_cry, max_pages=None, client_homepage_url=None)["vertical"] == "competitive"

    # max_pages argument override vs settings
    s_mp = {**base_geo, "max_pages_in_plan": 20}
    assert _settings_snapshot(s_mp, max_pages=5, client_homepage_url=None)["max_pages_in_plan"] == 5
    assert _settings_snapshot(s_mp, max_pages=None, client_homepage_url=None)["max_pages_in_plan"] == 20

    # max_pages=0 argument is preserved; settings max_pages_in_plan=0 is omitted (falsy)
    assert _settings_snapshot(base_geo, max_pages=0, client_homepage_url=None)["max_pages_in_plan"] == 0
    s_zero = {**base_geo, "max_pages_in_plan": 0}
    assert "max_pages_in_plan" not in _settings_snapshot(s_zero, max_pages=None, client_homepage_url=None)

    # Excluded link types alias mapping and fallback
    s_ex = {**base_geo, "excluded_link_types": ["article", "catalog", "custom_type"]}
    snap_ex = _settings_snapshot(s_ex, max_pages=None, client_homepage_url=None)
    assert snap_ex["excluded_link_types"] == ["articles", "regional_directory", "custom_type"]

    # Mutation isolation for lists
    orig_langs = ["en", "ru"]
    orig_prio = ["https://example.com/a"]
    s_mut = {**base_geo, "languages": orig_langs, "priority_pages": orig_prio}
    snap_mut = _settings_snapshot(s_mut, max_pages=None, client_homepage_url=None)
    orig_langs.append("de")
    orig_prio.append("https://example.com/b")
    assert snap_mut["languages"] == ["en", "ru"]
    assert snap_mut["priority_pages"] == ["https://example.com/a"]

    # Falsy omission
    s_empty = {
        **base_geo,
        "excluded_link_types": [],
        "languages": [],
        "priority_pages": [],
    }
    snap_empty = _settings_snapshot(s_empty, max_pages=None, client_homepage_url="")
    assert list(snap_empty.keys()) == ["geography"]
