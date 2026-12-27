"""Offline Ahrefs harness: fixtures, transport, and a hard socket block."""

from __future__ import annotations

import os
import re
import socket
from datetime import date, timedelta

import pytest

from tests.offline_ahrefs import (
    COLLECTOR_ENDPOINTS,
    DUMMY_API_KEY,
    ENDPOINTS,
    FIXTURES_DIR,
    AhrefsHttpError,
    AhrefsTimeout,
    FakeTransport,
    SocketBlockedError,
    UnknownRouteError,
    block_sockets,
    injectable_kwargs,
    load_fixture,
)
from tests.offline_ahrefs.catalog import COMPETITOR_N_MAX, COMPETITOR_N_MIN, TZ_ONLY_ENDPOINTS


def test_healthy_fixtures_cover_every_endpoint() -> None:
    for name, endpoint in ENDPOINTS.items():
        body = load_fixture("healthy", name)
        assert isinstance(body, dict)
        assert endpoint.wrapper in body
        if endpoint.list_field:
            rows = body[endpoint.list_field]
            assert isinstance(rows, list)
            assert rows, f"{name} healthy fixture must contain at least one row"
            for field in endpoint.required_fields:
                assert field in rows[0], f"{name} row missing {field}"
        else:
            inner = body[endpoint.wrapper]
            assert isinstance(inner, dict)
            for field in endpoint.required_fields:
                assert field in inner, f"{name} missing {field}"


def test_collector_endpoints_match_collect_ahrefs() -> None:
    expected = {
        "top-pages",
        "url-rating-history",
        "all-backlinks",
        "domain-rating",
        "backlinks-stats",
        "metrics",
        "organic-competitors",
        "organic-keywords",
    }
    assert set(COLLECTOR_ENDPOINTS) == expected
    assert set(TZ_ONLY_ENDPOINTS) == {
        "refdomains",
        "anchors",
        "broken-backlinks",
        "limits-and-usage",
    }


def test_healthy_transport_serves_collector_paths() -> None:
    transport = FakeTransport.for_case("healthy")
    with block_sockets():
        dr = transport.get(
            "/v3/site-explorer/domain-rating",
            params={"target": "client.example", "date": date.today().isoformat()},
        )
    assert dr.status_code == 200
    assert dr.json()["domain_rating"]["domain_rating"] == 42.0

    stats = transport.request("GET", "backlinks-stats", params={"target": "client.example"})
    assert stats.json()["metrics"]["live"] == 1200
    assert stats.json()["metrics"]["live_refdomains"] == 180

    year_ago = (date.today() - timedelta(days=365)).isoformat()
    old = transport.request(
        "GET",
        "https://api.ahrefs.com/v3/site-explorer/backlinks-stats",
        params={"target": "client.example", "date": year_ago, "mode": "subdomains"},
    )
    assert old.json()["metrics"]["live"] == 900

    pages = transport.get("top-pages", params={"target": "client.example", "select": "url,ur"})
    first = pages.json()["pages"][0]
    assert set(first) <= {"url", "ur"}
    assert first["url"] == "https://client.example/"
    assert first["ur"] == 28.5


def test_empty_and_partial_cases() -> None:
    empty = FakeTransport.for_case("empty")
    bl = empty.get("all-backlinks", params={"target": "client.example"})
    assert bl.status_code == 200
    assert bl.json()["backlinks"] == []

    kws = empty.get("organic-keywords", params={"target": "client.example", "country": "us"})
    assert kws.json()["keywords"] == []

    comps = empty.get("organic-competitors", params={"target": "client.example", "country": "us"})
    assert comps.json()["competitors"] == []

    partial = FakeTransport.for_case("partial")
    metrics = partial.get("metrics", params={"target": "client.example"})
    inner = metrics.json()["metrics"]
    assert "org_keywords" in inner
    assert "org_traffic" not in inner

    top = partial.get("top-pages", params={"target": "client.example"})
    assert "ur" not in top.json()["pages"][0]


def test_rate_limited_has_retry_after() -> None:
    transport = FakeTransport.for_case("rate_limited")
    resp = transport.get("/v3/site-explorer/domain-rating", params={"target": "client.example"})
    assert resp.status_code == 429
    assert resp.retry_after == 2.0
    assert resp.headers["Retry-After"] == "2"
    assert resp.json()["error"] == "Too Many Requests"
    with pytest.raises(AhrefsHttpError) as exc:
        resp.raise_for_status()
    assert exc.value.status_code == 429
    assert exc.value.retry_after == 2.0


def test_error_401_500_and_timeout() -> None:
    unauthorized = FakeTransport.for_case("error_401")
    resp = unauthorized.get("domain-rating")
    assert resp.status_code == 401
    assert "error" in resp.json()

    server = FakeTransport.for_case("error_500")
    resp = server.get("metrics")
    assert resp.status_code == 500

    timed = FakeTransport.for_case("timeout")
    with pytest.raises(AhrefsTimeout):
        timed.get("domain-rating")


def test_socket_block_raises_without_touching_ahrefs() -> None:
        # 192.0.2.0/24 is a DOCUMENTATION network, not api.ahrefs.com.
    with block_sockets():
        with pytest.raises(SocketBlockedError):
            socket.socket()
        with pytest.raises(SocketBlockedError):
            socket.create_connection(("192.0.2.1", 1), timeout=0.1)


def test_fake_transport_works_while_sockets_are_blocked() -> None:
    transport = FakeTransport.for_case("healthy")
    with block_sockets():
        body = transport.request(
            "GET",
            "/v3/subscription-info/limits-and-usage",
        ).json()
    usage = body["limits_and_usage"]
    assert usage["units_limit_workspace"] == 400000
    assert usage["units_limit_api_key"] is None
    assert usage["usage_reset_date"] == "2026-09-14"


def test_works_when_ahrefs_api_key_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    assert "AHREFS_API_KEY" not in os.environ
    kwargs = injectable_kwargs("healthy")
    assert kwargs["api_key"] == DUMMY_API_KEY
    assert kwargs["api_key"] == "test-not-a-real-key"
    transport = kwargs["transport"]
    assert transport.get("domain-rating").status_code == 200


def test_refuses_real_looking_authorization_header() -> None:
    transport = FakeTransport.for_case("healthy")
    with pytest.raises(RuntimeError, match="real-looking"):
        transport.get(
            "domain-rating",
            headers={"Authorization": "Bearer " + ("x" * 40)},
        )
    ok = transport.get(
        "domain-rating",
        headers={"Authorization": f"Bearer {DUMMY_API_KEY}"},
    )
    assert ok.status_code == 200


def test_unknown_route_fails_loudly() -> None:
    transport = FakeTransport.for_case("healthy")
    with pytest.raises(UnknownRouteError, match="no fixture"):
        transport.get("/v3/site-explorer/does-not-exist")


def test_select_and_standard_row_cap() -> None:
    transport = FakeTransport.for_case("healthy", plan_row_cap=2)
    resp = transport.get(
        "all-backlinks",
        params={"target": "client.example", "select": "is_dofollow", "limit": 1000},
    )
    rows = resp.json()["backlinks"]
    assert len(rows) == 2
    assert all(set(row) == {"is_dofollow"} for row in rows)


def test_competitor_fixture_supports_n_from_three_to_six() -> None:
    rows = load_fixture("healthy", "organic-competitors")["competitors"]
    assert len(rows) >= COMPETITOR_N_MAX
    picked = rows[:COMPETITOR_N_MIN]
    assert len(picked) == 3
    picked_max = rows[:COMPETITOR_N_MAX]
    assert len(picked_max) == 6
    domains = [row["competitor_domain"] for row in rows]
    assert len(domains) == len(set(domains))


def test_classification_fields_present_on_healthy_backlinks() -> None:
    # Ten fields from the deterministic layer in specification appendix B.
    needed = {
        "url_from",
        "root_name_source",
        "is_content",
        "link_type",
        "is_dofollow",
        "page_type_source",
        "page_category_source",
        "powered_by",
        "is_spam",
        "domain_rating_source",
    }
    row = load_fixture("healthy", "all-backlinks")["backlinks"][0]
    assert needed <= set(row)


def test_fixtures_contain_no_secrets() -> None:
    for path in FIXTURES_DIR.rglob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "AIza" not in text
        assert "Bearer " not in text
        assert "AHREFS_API_KEY" not in text
        assert DUMMY_API_KEY not in text
        assert not re.search(r"\b[0-9a-fA-F]{32,}\b", text)


def test_empty_and_partial_files_exist_for_every_endpoint() -> None:
    for case in ("empty", "partial"):
        for name in ENDPOINTS:
            path = FIXTURES_DIR / case / f"{name}.json"
            assert path.is_file(), path
