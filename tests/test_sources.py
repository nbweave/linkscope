# -*- coding: utf-8 -*-
"""Source layer: FixtureSource cases, AhrefsSource on FakeTransport, stub."""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Mapping

import pytest

from linkscope.budget.units import (
    MAX_COMPETITORS,
    MIN_COMPETITORS,
    Plan,
    RowLimits,
    estimate_collect_upper_units,
    unit_cost,
)
from linkscope.sources.ahrefs import AhrefsSource, HttpxTransport
from linkscope.sources.base import (
    CLASSIFICATION_FIELDS,
    MetricSource,
    MissingApiKeyError,
    PreflightRefused,
    SourceHttpError,
    SourceTimeout,
)
from linkscope.sources.dataforseo import REMAINING_WORK, DataForSEOSource
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    AhrefsTimeout,
    FakeTransport,
    SocketBlockedError,
    block_sockets,
    injectable_kwargs,
)


class _FlipTransport:
    """First N calls go to `first`, the rest to `then`."""

    def __init__(self, first: FakeTransport, then: FakeTransport, flips: int = 1) -> None:
        self.first = first
        self.then = then
        self.flips = flips
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append({"method": method, "path": path, "params": dict(params or {})})
        target = self.first if len(self.calls) <= self.flips else self.then
        return target.request(
            method, path, params=params, headers=headers, timeout=timeout
        )


class _TimeoutThenHealthy:
    def __init__(self) -> None:
        self.healthy = FakeTransport.for_case("healthy")
        self.calls = 0

    def request(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls == 1:
            raise AhrefsTimeout("recorded timeout")
        return self.healthy.request(*args, **kwargs)


def _no_sleep(_seconds: float) -> None:
    return None


def _ahrefs(case: str = "healthy", **kwargs: Any) -> AhrefsSource:
    packed = injectable_kwargs(case)
    packed.update(kwargs)
    packed.setdefault("sleep", _no_sleep)
    return AhrefsSource(**packed)


def test_fixture_healthy() -> None:
    src: MetricSource = FixtureSource("healthy")
    host = "client.example"
    on = date(2026, 8, 17)
    with block_sockets():
        dr = src.domain_rating(host, on=on)
        stats = src.backlink_stats(host, today=on)
        organic = src.organic_metrics(host, on=on)
        ur = src.homepage_url_rating(host, on=on)
        dof = src.dofollow_sample(host)
        keywords = src.organic_keywords(host, country="us", on=on)
        rivals = src.organic_competitors(host, country="us", on=on)
        pages = src.top_pages(host, on=on)
        refs = src.referring_domains(host, on=on)
        anchors = src.anchors(host, on=on)
        usage = src.limits_and_usage()
        donors = src.classification_backlinks(host, limit=10)
    assert dr.domain_rating == 42.0
    assert dr.partial is False
    assert stats.today.live == 1200
    assert stats.today.live_refdomains == 180
    assert stats.year_ago.live == 900
    assert stats.year_ago.live_refdomains == 140
    assert stats.links_growth == 300
    assert stats.domains_growth == 40
    assert organic.org_traffic == 3500
    assert organic.org_keywords == 420
    assert ur.url_rating == 28.5
    assert ur.source == "top_pages"
    assert ur.extra_history_call is False
    assert dof.total == 5
    assert dof.dofollow == 3
    assert dof.formatted == "60%/40%"
    assert len(keywords) == 5
    assert keywords[0].keyword == "client example"
    assert len(rivals) >= MAX_COMPETITORS
    assert {row.domain for row in rivals} >= {
        "rival-a.example",
        "rival-b.example",
        "rival-c.example",
        "rival-d.example",
        "rival-e.example",
        "rival-f.example",
    }
    assert pages[0].url == "https://client.example/"
    assert pages[0].ur == 28.5
    assert refs[0].domain == "donor-1.example"
    assert anchors[0].anchor == "client example"
    assert usage.units_limit_workspace == 400_000
    assert usage.units_usage_workspace == 21_437
    assert usage.remaining == 400_000 - 21_437
    assert usage.reset_day == 14
    assert len(donors) == 5
    assert donors[0].is_dofollow is True
    assert {field for field in CLASSIFICATION_FIELDS} <= {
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


def test_fixture_empty() -> None:
    src = FixtureSource("empty")
    host = "client.example"
    with block_sockets():
        dr = src.domain_rating(host)
        stats = src.backlink_stats(host)
        organic = src.organic_metrics(host)
        ur = src.homepage_url_rating(host)
        dof = src.dofollow_sample(host)
        keywords = src.organic_keywords(host, country="us")
        rivals = src.organic_competitors(host, country="us")
        pages = src.top_pages(host)
        refs = src.referring_domains(host)
        anchors = src.anchors(host)
        donors = src.classification_backlinks(host, limit=10)
    assert dr.domain_rating == 0.0
    assert dr.partial is False
    assert stats.today.live == 0
    assert stats.year_ago.live == 0
    assert stats.links_growth == 0
    assert organic.org_traffic == 0
    assert organic.org_keywords == 0
    assert ur.url_rating == 0.0
    assert ur.source == "missing"
    assert dof.total == 0
    assert dof.formatted == "0%/0%"
    assert keywords == ()
    assert rivals == ()
    assert pages == ()
    assert refs == ()
    assert anchors == ()
    assert donors == ()


def test_fixture_partial() -> None:
    src = FixtureSource("partial")
    host = "client.example"
    with block_sockets():
        dr = src.domain_rating(host)
        stats = src.backlink_stats(host)
        organic = src.organic_metrics(host)
        ur = src.homepage_url_rating(host)
        keywords = src.organic_keywords(host, country="us")
        rivals = src.organic_competitors(host, country="us")
        pages = src.top_pages(host)
        dof = src.dofollow_sample(host)
        usage = src.limits_and_usage()
    assert dr.domain_rating is None
    assert dr.partial is True
    assert stats.today.live == 1200
    assert stats.today.live_refdomains is None
    assert stats.today.partial is True
    assert stats.domains_growth is None
    assert organic.org_keywords == 420
    assert organic.org_traffic is None
    assert organic.partial is True
    assert ur.partial is True or ur.source in {"missing", "top_pages", "url_rating_history"}
    assert keywords[0].keyword == "buy widgets online"
    assert keywords[0].volume is None
    assert rivals[0].domain == "rival-a.example"
    assert rivals[0].keywords_common is None
    assert pages[0].url == "https://client.example/"
    assert pages[0].ur is None
    assert dof.partial is True
    assert usage.remaining is None
    assert usage.subscription == "standard"


def test_fixture_competitors_are_not_hardcoded_to_three() -> None:
    rivals = FixtureSource("healthy").organic_competitors(
        "client.example", country="us"
    )
    assert MIN_COMPETITORS == 3
    assert len(rivals) >= MAX_COMPETITORS
    for n in range(MIN_COMPETITORS, MAX_COMPETITORS + 1):
        picked = rivals[:n]
        assert len(picked) == n
    assert len(rivals[:3]) != len(rivals)


def test_fixture_manual_example_keeps_seven_rivals() -> None:
    src = FixtureSource.from_manual_example()
    with block_sockets():
        dr = src.domain_rating("client-gaming.example")
        stats = src.backlink_stats("client-gaming.example")
        rivals = src.organic_competitors("client-gaming.example", country="us")
    assert dr.domain_rating == 69
    assert stats.today.live == 14600
    assert stats.links_growth == 5900
    assert len(rivals) == 7
    assert rivals[0].domain == "peer-beta.example"


def test_ahrefs_healthy_with_fake_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    src = _ahrefs("healthy")
    host = "client.example"
    with block_sockets():
        dr = src.domain_rating(host)
        stats = src.backlink_stats(host)
        organic = src.organic_metrics(host)
        ur = src.homepage_url_rating(host)
        dof = src.dofollow_sample(host)
        keywords = src.organic_keywords(host, country="us")
        rivals = src.organic_competitors(host, country="us")
        pages = src.top_pages(host)
        refs = src.referring_domains(host)
        anchors = src.anchors(host)
        usage = src.limits_and_usage()
        none = src.classification_backlinks(host)
    assert isinstance(src._transport, FakeTransport)
    assert dr.domain_rating == 42.0
    assert stats.today.live == 1200
    assert stats.year_ago.live == 900
    assert organic.org_traffic == 3500
    assert ur.url_rating == 28.5
    assert dof.dofollow == 3
    assert len(keywords) == 5
    assert len(rivals) >= MAX_COMPETITORS
    assert pages[0].ur == 28.5
    assert refs[0].domain == "donor-1.example"
    assert anchors[0].anchor == "client example"
    assert usage.units_limit_workspace == 400_000
    assert none == ()
    assert src.units_consumed > 0
    assert src.paid_calls >= 10


def test_ahrefs_retries_429_then_success() -> None:
    sleeps: list[float] = []
    transport = _FlipTransport(
        FakeTransport.for_case("rate_limited"),
        FakeTransport.for_case("healthy"),
    )
    src = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        sleep=sleeps.append,
    )
    with block_sockets():
        dr = src.domain_rating("client.example")
    assert dr.domain_rating == 42.0
    assert sleeps == [2.0]
    assert len(transport.calls) == 2
    assert src.paid_calls == 1
    assert src.units_consumed == unit_cost(1, 2)


def test_ahrefs_401_is_not_retried() -> None:
    sleeps: list[float] = []
    transport = FakeTransport.for_case("error_401")
    src = AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, sleep=sleeps.append
    )
    with block_sockets():
        with pytest.raises(SourceHttpError) as exc:
            src.domain_rating("client.example")
    assert exc.value.status_code == 401
    assert sleeps == []
    assert len(transport.calls) == 1
    assert src.paid_calls == 0


def test_ahrefs_timeout_is_retried_then_succeeds() -> None:
    sleeps: list[float] = []
    transport = _TimeoutThenHealthy()
    src = AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, sleep=sleeps.append
    )
    with block_sockets():
        dr = src.domain_rating("client.example")
    assert dr.domain_rating == 42.0
    assert sleeps == [2.0]
    assert transport.calls == 2


def test_ahrefs_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="AHREFS_API_KEY is not set"):
        AhrefsSource(transport=FakeTransport.for_case("healthy"))
    with pytest.raises(MissingApiKeyError):
        AhrefsSource(transport=FakeTransport.for_case("healthy"), api_key="")


def test_ahrefs_preflight_refuses_when_balance_cannot_cover_report() -> None:
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "limits-and-usage",
        body={
            "limits_and_usage": {
                "subscription": "standard",
                "units_limit_workspace": 10_000,
                "units_usage_workspace": 9_500,
                "units_limit_api_key": None,
                "units_usage_api_key": 0,
                "usage_reset_date": "2026-09-14",
            }
        },
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=_no_sleep)
    with block_sockets():
        with pytest.raises(PreflightRefused) as exc:
            src.preflight(4, today=date(2026, 8, 17), dept_daily_use=0)
    assert exc.value.result.allowed is False
    assert exc.value.result.n_competitors == 4
    assert exc.value.result.needed > exc.value.result.remaining_after_dept


def test_ahrefs_preflight_allows_healthy_balance() -> None:
    src = _ahrefs("healthy")
    with block_sockets():
        result = src.preflight(5, today=date(2026, 8, 17), dept_daily_use=0)
    assert result.allowed is True
    assert result.n_competitors == 5
    assert result.reason == "ok"


def test_ahrefs_preflight_uses_its_configured_collection_budget() -> None:
    limits = RowLimits(top_pages=25, url_rating_history=1)
    src = _ahrefs("healthy", plan="Lite", row_limits=limits)
    expected = estimate_collect_upper_units(3, "Lite", limits)
    with block_sockets():
        result = src.preflight(3, today=date(2026, 8, 17), dept_daily_use=0)
    # Owner-selected one-attempt admission. Runtime retries stay on the loop.
    assert src._collection_request_attempts == 3
    assert result.needed == expected


def test_ahrefs_default_report_budget_matches_tz_12_2() -> None:
    now = [0.0]
    src = _ahrefs("healthy", clock=lambda: now[0])

    with block_sockets():
        src.domain_rating("client.example")
        now[0] = 139.999
        src.domain_rating("client.example")
        now[0] = 140.0
        with pytest.raises(SourceTimeout, match="wall-clock budget exhausted"):
            src.domain_rating("client.example")


def test_ahrefs_applies_plan_row_cap() -> None:
    transport = FakeTransport.for_case("healthy", plan_row_cap=100)
    src = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        plan="Lite",
        sleep=_no_sleep,
    )
    with block_sockets():
        src.dofollow_sample("client.example")
    sent = transport.calls[-1]["params"]["limit"]
    assert sent == "100"


def test_ahrefs_counts_units_through_budget_model() -> None:
    src = _ahrefs("healthy")
    with block_sockets():
        src.domain_rating("client.example")
    assert src.units_consumed == unit_cost(1, 2)
    assert src.ledger[0].endpoint == "domain-rating"
    assert src.ledger[0].requested_rows == 1
    assert src.ledger[0].returned_rows == 1
    src.organic_competitors("client.example", country="us")
    entry = src.ledger[-1]
    assert entry.endpoint == "organic-competitors"
    assert entry.requested_rows == 20
    assert entry.returned_rows == 8
    assert entry.planned_upper_units == 260
    assert entry.measured_units == 104
    assert src.units_consumed == src.measured_units
    assert src.planned_upper_units > src.measured_units


def test_live_transport_blocked_when_constructed_incorrectly() -> None:
    # This is the only place that creates a live transport. The address belongs
    # to a DOCUMENTATION network, not api.ahrefs.com; DNS and paid APIs stay untouched.
    with block_sockets():
        transport = HttpxTransport(base_url="https://192.0.2.1", timeout=0.2)
        try:
            transport.request("GET", "/v3/site-explorer/domain-rating")
        except SocketBlockedError:
            return
        except Exception as exc:
            if _caused_by_socket_block(exc):
                return
            raise
        raise AssertionError("live transport reached the network")


def test_ahrefs_without_injected_transport_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        src = AhrefsSource(
            api_key=DUMMY_API_KEY,
            live_base_url="https://192.0.2.1",
            timeout=0.2,
            sleep=_no_sleep,
        )
        try:
            src.domain_rating("client.example")
        except SocketBlockedError:
            return
        except Exception as exc:
            if _caused_by_socket_block(exc):
                return
            raise
        raise AssertionError("AhrefsSource opened a live socket")


def test_dataforseo_is_unimplemented_stub() -> None:
    assert REMAINING_WORK
    assert any("N in 3..6" in item for item in REMAINING_WORK)
    src = DataForSEOSource()
    with pytest.raises(NotImplementedError, match="Remaining work"):
        src.domain_rating("example.com")
    with pytest.raises(NotImplementedError):
        src.preflight(4)


def test_classification_hook_default_is_zero_depth() -> None:
    src = _ahrefs("healthy")
    with block_sockets():
        rows = src.classification_backlinks("client.example")
    assert rows == ()
    assert src.paid_calls == 0


def _caused_by_socket_block(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, SocketBlockedError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def test_ahrefs_anchors_strict_query_contract_and_400_rejection() -> None:
    # LIVE-ANCHORS-01 (2026-09-01) observed a live 400 for a request that sent
    # date and no select. The official get-anchors page (read 2026-09-23) lists
    # history with live / since: / all_time, default all_time, so history=live
    # is an accepted parameter; date and a missing select stay rejected here.
    transport = FakeTransport.for_case("healthy")

    def _is_invalid_anchors_call(params: Mapping[str, str]) -> bool:
        return (
            params.get("select") != "anchor"
            or "date" in params
            or params.get("history", "live") != "live"
        )

    transport.register(
        "GET",
        "/v3/site-explorer/anchors",
        status_code=400,
        body={"error": "invalid query: select must be 'anchor', date forbidden"},
        pred=_is_invalid_anchors_call,
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        anchors = src.anchors("client.example", on=date(2026, 8, 17), limit=250)
    assert len(anchors) > 0
    assert anchors[0].anchor == "client example"
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["path"] == "/v3/site-explorer/anchors"
    assert call["params"] == {
        "target": "client.example",
        "mode": "subdomains",
        "limit": "250",
        "select": "anchor",
        "history": "live",
    }
    assert "date" not in call["params"]


def test_ahrefs_400_raises_source_http_error_and_does_not_charge() -> None:
    from linkscope.sources.base import SourceHttpError

    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        status_code=400,
        body={"error": "Bad request"},
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        with pytest.raises(SourceHttpError) as exc_info:
            src.domain_rating("client.example")
    assert exc_info.value.status_code == 400
    assert src.paid_calls == 0
    assert src.ledger == []


def test_ahrefs_all_backlinks_emits_no_offset_parameter() -> None:
    """E1: exact classification request contains target, mode, limit, select, aggregation and no offset."""
    transport = FakeTransport.for_case("healthy")

    def _reject_if_offset(params: Mapping[str, Any]) -> bool:
        return "offset" in params

    transport.register(
        "GET",
        "/v3/site-explorer/all-backlinks",
        status_code=400,
        body={"error": "invalid parameter: offset is not allowed in OAS contract"},
        pred=_reject_if_offset,
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)

    with block_sockets():
        # 1. dofollow_sample
        dof = src.dofollow_sample("client.example", limit=100)
        assert dof.total == 5
        dof_call = next(c for c in reversed(transport.calls) if c["path"] == "/v3/site-explorer/all-backlinks")
        assert "offset" not in dof_call["params"]
        assert dof_call["params"] == {
            "target": "client.example",
            "mode": "subdomains",
            "limit": "100",
            "select": "is_dofollow",
            "aggregation": "1_per_domain",
            "history": "live",
        }

        # 2. classification_backlinks
        donors = src.classification_backlinks("client.example", limit=100)
        assert len(donors) == 5
        class_call = next(c for c in reversed(transport.calls) if c["path"] == "/v3/site-explorer/all-backlinks")
        assert "offset" not in class_call["params"]
        assert class_call["params"]["target"] == "client.example"
        assert class_call["params"]["mode"] == "subdomains"
        assert class_call["params"]["limit"] == "100"
        assert class_call["params"]["aggregation"] == "1_per_domain"
        assert class_call["params"]["select"] == ",".join(CLASSIFICATION_FIELDS)
        assert class_call["params"]["history"] == "live"
        assert set(class_call["params"]) == {
            "target", "mode", "limit", "select", "aggregation", "history",
        }


def test_ahrefs_backward_compatibility_when_no_headers_present() -> None:
    """E2: headerless transport retains exact current rows, ordering, planned and measured totals."""
    transport = FakeTransport.for_case("healthy")
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)

    with block_sockets():
        dr = src.domain_rating("client.example")
    assert dr.domain_rating == 42.0
    entry = src.ledger[-1]
    assert entry.endpoint == "domain-rating"
    assert entry.requested_rows == 1
    assert entry.returned_rows == 1
    assert entry.planned_upper_units == 50
    assert entry.measured_units == 50
    assert entry.modeled_units == 50
    assert dict(entry.headers) == {}
    assert src.measured_units == 50
    assert src.units_consumed == 50


@pytest.mark.parametrize(
    ("header_key", "header_val", "expected_units"),
    [
        ("X-Api-Units-Cost-Total-Actual", "125", 125),
        ("x-api-units-cost-total-actual", "125", 125),
        ("X-API-UNITS-COST-TOTAL-ACTUAL", " 125 \n", 125),
        ("x-Api-Units-Cost-Total-Actual", "\t125\t", 125),
    ],
)
def test_ahrefs_header_extraction_mixed_case_and_whitespace(
    header_key: str, header_val: str, expected_units: int
) -> None:
    """E3: case-insensitive header extraction with whitespace tolerance."""
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={
            header_key: header_val,
            "X-Api-Units-Cost-Total": "150",
            "X-Api-Rows": " 1 ",
            "X-Api-Cache": "hit",
        },
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        src.domain_rating("client.example")
    assert src.measured_units == expected_units
    entry = src.ledger[-1]
    assert entry.measured_units == expected_units
    assert entry.modeled_units == 50
    assert dict(entry.headers) == {
        "x-api-units-cost-total-actual": 125,
        "x-api-units-cost-total": 150,
        "x-api-rows": 1,
        "x-api-cache": "hit",
    }


def test_ahrefs_header_actual_zero_cost_bypasses_floor_50() -> None:
    """E3: a valid vendor actual units value of 0 stays 0 and must not fall back to 50."""
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={
            "X-Api-Units-Cost-Total-Actual": "0",
            "X-Api-Units-Cost-Total": "50",
            "X-Api-Cache": "hit",
            "X-Api-Rows": "1",
        },
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        src.domain_rating("client.example")

    assert src.measured_units == 0
    assert src.units_consumed == 0
    assert src.ledger[-1].measured_units == 0
    assert src.ledger[-1].modeled_units == 50
    assert dict(src.ledger[-1].headers)["x-api-units-cost-total-actual"] == 0
    assert dict(src.ledger[-1].headers)["x-api-cache"] == "hit"


@pytest.mark.parametrize(
    "bad_cost_val",
    ["-5", "-1", "abc", "12.34", "", "None", "NaN", "{}", "[]", "1e5"],
)
def test_ahrefs_header_malformed_cost_graceful_fallback(bad_cost_val: str) -> None:
    """E3: malformed, missing or negative values preserve current modeled fallback and never raise."""
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={"X-Api-Units-Cost-Total-Actual": bad_cost_val},
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        dr = src.domain_rating("client.example")
    assert dr.domain_rating == 42.0
    assert src.measured_units == 50
    assert src.ledger[-1].measured_units == 50
    assert src.ledger[-1].modeled_units == 50
    assert "x-api-units-cost-total-actual" not in dict(src.ledger[-1].headers)


@pytest.mark.parametrize(
    ("cache_val", "expected_recorded"),
    [
        ("hit", "hit"),
        ("HIT", "hit"),
        ("miss", "miss"),
        ("Miss", "miss"),
        ("no_cache", "no_cache"),
        ("NO_CACHE", "no_cache"),
    ],
)
def test_ahrefs_cache_header_enum_normalized(
    cache_val: str, expected_recorded: str
) -> None:
    """F2: x-api-cache is the documented textual enum, matched case-insensitively."""
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={"X-Api-Cache": cache_val},
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        src.domain_rating("client.example")
    assert dict(src.ledger[-1].headers)["x-api-cache"] == expected_recorded


def test_ahrefs_cache_hit_with_zero_actual_units_recorded() -> None:
    """F2: a cache hit with actual units 0 yields measured 0, modeled 50, cache 'hit'."""
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={
            "X-Api-Cache": "hit",
            "X-Api-Units-Cost-Total-Actual": "0",
        },
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        src.domain_rating("client.example")
    entry = src.ledger[-1]
    assert entry.measured_units == 0
    assert src.units_consumed == 0
    assert entry.modeled_units == 50
    assert dict(entry.headers)["x-api-cache"] == "hit"


@pytest.mark.parametrize(
    "bad_cache_val",
    ["0", "1", "", "HIT-ish", "yes", "true", "cached"],
)
def test_ahrefs_cache_header_rejects_non_enum_values(bad_cache_val: str) -> None:
    """F2: any cache value outside hit/miss/no_cache is silently dropped."""
    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={"X-Api-Cache": bad_cache_val},
    )
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        dr = src.domain_rating("client.example")
    assert dr.domain_rating == 42.0
    assert "x-api-cache" not in dict(src.ledger[-1].headers)


def test_ahrefs_classification_zero_or_negative_limit_short_circuits() -> None:
    transport = FakeTransport.for_case("healthy")
    src = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, sleep=lambda _s: None)
    with block_sockets():
        assert src.classification_backlinks("client.example", limit=0) == ()
        assert src.classification_backlinks("client.example", limit=-5) == ()
    assert src.paid_calls == 0
    assert len(transport.calls) == 0


# --- exact non-spam referring domains (non-spam exact) -------------------------

EXACT_HOST = "client.example"
EXACT_PATH = "/v3/site-explorer/refdomains"


def _exact_source(
    *,
    row_budget: int,
    pages: list[list[str] | dict[str, Any]],
    total: int | None = 10,
    plan_row_cap: int = 250,
) -> AhrefsSource:
    """AhrefsSource whose refdomains route replays `pages` in cursor order.

    Each element is either a list of RAW vendor domain strings for the next
    page, or a raw body dict for a deliberately malformed response. The
    aggregate is seeded the only way production can seed it: through
    backlink_stats, which the dedicated test below proves.
    """
    transport = FakeTransport(plan_row_cap=plan_row_cap)
    served: list[int] = [0]
    # The page size the source requests comes from its own plan row cap, so
    # the injected plan and the fake vendor cap must agree.
    plan = Plan("Test", 1_000_000, plan_row_cap)

    def _body_for(index: int) -> Any:
        page = pages[index]
        if isinstance(page, dict):
            return page
        return {"refdomains": [{"domain": name} for name in page]}

    for index in range(len(pages)):
        transport.register(
            "GET",
            EXACT_PATH,
            body=_body_for(index),
            pred=(lambda _p, want=index: served[0] == want),
        )

    original = transport.request

    def _counting_request(method, path, **kwargs):  # type: ignore[no-untyped-def]
        response = original(method, path, **kwargs)
        if path.rstrip("/").endswith("refdomains"):
            served[0] += 1
        return response

    transport.request = _counting_request  # type: ignore[assignment]

    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=date(2026, 9, 2),
        plan=plan,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=row_budget,
    )
    if total is not None:
        source._live_refdomains[EXACT_HOST] = total
    return source


def _exact(source: AhrefsSource) -> Any:
    return source.exact_non_spam_refdomains(EXACT_HOST)


def _refdomain_calls(source: AhrefsSource) -> list[dict[str, Any]]:
    return [
        call
        for call in source._transport.calls  # type: ignore[attr-defined]
        if call["path"].rstrip("/").endswith("refdomains")
    ]


def test_exact_nonspam_disabled_by_default_makes_no_request() -> None:
    source = _exact_source(row_budget=0, pages=[[]])
    assert _exact(source) is None
    assert source.ledger == []


def test_exact_nonspam_zero_spam_returns_the_whole_aggregate() -> None:
    source = _exact_source(row_budget=100, pages=[[]], total=10)
    evidence = _exact(source)
    assert evidence is not None
    assert evidence.current == 10
    assert evidence.year_ago is None
    assert evidence.basis == "exact_population"
    assert evidence.source == "ahrefs"


def test_exact_nonspam_multi_page_subtracts_unique_spam_domains() -> None:
    source = _exact_source(
        row_budget=100,
        pages=[["a.example", "b.example"], ["c.example"], []],
        total=10,
        plan_row_cap=2,
    )
    evidence = _exact(source)
    assert evidence is not None
    assert evidence.current == 7


def test_exact_nonspam_short_page_must_be_followed_by_an_empty_page() -> None:
    source = _exact_source(
        row_budget=100, pages=[["a.example"], []], total=10, plan_row_cap=2
    )
    evidence = _exact(source)
    assert evidence is not None
    assert evidence.current == 9
    assert len(_refdomain_calls(source)) == 2


def test_exact_nonspam_requires_the_aggregate_from_this_collection() -> None:
    source = _exact_source(row_budget=100, pages=[[]], total=None)
    assert _exact(source) is None
    assert source.ledger == []


def test_exact_nonspam_backlink_stats_is_what_seeds_the_aggregate() -> None:
    """No hand-seeding: a real backlink_stats call fills the cache."""
    source = AhrefsSource(
        **injectable_kwargs("healthy"),
        retries=0,
        sleep=lambda _seconds: None,
        today=date(2026, 2, 1),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=100,
    )
    assert source._live_refdomains == {}
    pair = source.backlink_stats("client.example")
    assert source._live_refdomains["client.example"] == pair.today.live_refdomains


# --- P0-1: the cursor is the raw vendor string, never a normalized host ----

def test_exact_nonspam_cursor_uses_the_raw_vendor_domain() -> None:
    """A full page ending in www.zebra.com must page from that exact string.

    normalize_host("www.zebra.com") is "zebra.com", which sorts AFTER
    "www.zebra.com", so a normalized cursor would ask for domain gt
    "zebra.com" and silently skip every raw row in between - undercounting
    spam and overstating exact non-spam G.
    """
    first = [f"d{index:03d}.example" for index in range(252)] + ["www.zebra.com"]
    assert len(first) == 253
    second = ["x.example", "y.example", "z.example"]
    source = _exact_source(
        row_budget=5000,
        pages=[first, second, []],
        total=1000,
        plan_row_cap=253,
    )
    evidence = _exact(source)
    assert evidence is not None
    # 253 + 3 spam domains found, none skipped.
    assert evidence.current == 1000 - 256
    where_clauses = [call["params"]["where"] for call in _refdomain_calls(source)]
    assert "www.zebra.com" in where_clauses[1]
    assert '"zebra.com"' not in where_clauses[1]


def test_exact_nonspam_raw_cursor_survives_a_page_ending_in_www() -> None:
    """The rows a normalized cursor would have skipped are still counted."""
    source = _exact_source(
        row_budget=5000,
        pages=[["www.zebra.com"], []],
        total=100,
        plan_row_cap=1,
    )
    evidence = _exact(source)
    assert evidence is not None
    assert evidence.current == 99
    assert "www.zebra.com" in _refdomain_calls(source)[1]["params"]["where"]


@pytest.mark.parametrize(
    ("pages", "cap"),
    (
        pytest.param([["www.a.example", "a.example"], []], 2, id="www_collapse"),
        pytest.param([["A.example", "a.example"], []], 2, id="case_collapse"),
    ),
)
def test_exact_nonspam_colliding_identities_fail_closed(
    pages: list[Any], cap: int
) -> None:
    """Two raw rows resolving to one host make the complement ambiguous."""
    source = _exact_source(row_budget=100, pages=pages, total=10, plan_row_cap=cap)
    assert _exact(source) is None


def test_exact_nonspam_identity_collision_across_pages_fails_closed() -> None:
    source = _exact_source(
        row_budget=100,
        pages=[["a.example"], ["www.a.example"], []],
        total=10,
        plan_row_cap=1,
    )
    assert _exact(source) is None


@pytest.mark.parametrize(
    ("pages", "cap"),
    (
        pytest.param(
            [["a.example", "b.example"], ["b.example", "c.example"], []],
            2,
            id="duplicate_across_pages",
        ),
        pytest.param([["b.example", "a.example"], []], 2, id="non_increasing_in_page"),
        pytest.param(
            [["b.example"], ["a.example"], []], 1, id="non_increasing_across_pages"
        ),
        pytest.param([["b.example"], ["b.example"], []], 1, id="cursor_stalled"),
        pytest.param([{"refdomains": [{"domain": ""}]}, []], 250, id="empty_domain"),
        pytest.param([{"refdomains": [{"domain": None}]}, []], 250, id="null_domain"),
        pytest.param([{"refdomains": [{"nope": "x"}]}, []], 250, id="missing_field"),
        pytest.param([{"refdomains": ["a.example"]}, []], 250, id="row_not_object"),
        pytest.param([{"refdomains": [{"domain": "   "}]}, []], 250, id="unresolvable"),
    ),
)
def test_exact_nonspam_anomalies_fail_closed(pages: list[Any], cap: int) -> None:
    source = _exact_source(row_budget=100, pages=pages, total=10, plan_row_cap=cap)
    assert _exact(source) is None


def test_exact_nonspam_more_spam_than_aggregate_is_a_contradiction() -> None:
    source = _exact_source(
        row_budget=100,
        pages=[["a.example", "b.example"], ["c.example"], []],
        total=2,
        plan_row_cap=2,
    )
    assert _exact(source) is None


# --- P1-3: the request sequence is bounded, not just the row count ---------

def test_exact_nonspam_nonempty_page_after_a_short_page_fails_closed() -> None:
    """Otherwise arbitrarily many short pages each cost the 50-unit floor."""
    source = _exact_source(
        row_budget=5000,
        pages=[["a.example"], ["b.example"], []],
        total=1000,
        plan_row_cap=250,
    )
    assert _exact(source) is None
    # Stopped at the offending page rather than paging on.
    assert len(_refdomain_calls(source)) == 2


def test_exact_nonspam_one_row_pages_cannot_outrun_the_reserve() -> None:
    """The reviewer's 1000 one-row pages counterexample, in miniature."""
    pages: list[Any] = [[f"d{index:04d}.example"] for index in range(50)]
    pages.append([])
    source = _exact_source(
        row_budget=5000, pages=pages, total=1000, plan_row_cap=250
    )
    assert _exact(source) is None
    assert len(_refdomain_calls(source)) == 2


def test_exact_nonspam_too_many_full_pages_fails_closed() -> None:
    source = _exact_source(
        row_budget=100,
        pages=[["a.example"], ["b.example"], ["c.example"], []],
        total=2,
        plan_row_cap=1,
    )
    assert _exact(source) is None


def test_exact_nonspam_exact_page_boundary_completes() -> None:
    """total is an exact multiple of the page size: full pages then empty."""
    source = _exact_source(
        row_budget=100,
        pages=[["a.example", "b.example"], ["c.example", "d.example"], []],
        total=4,
        plan_row_cap=2,
    )
    evidence = _exact(source)
    assert evidence is not None
    assert evidence.current == 0


# --- P1-2: the shared ceiling is reserved atomically ----------------------

def test_exact_nonspam_target_must_fit_the_remaining_budget_before_paging() -> None:
    """One below, at, and above the per-target admission boundary."""
    for total, expected in ((9, 8), (10, 9), (11, None)):
        source = _exact_source(
            row_budget=10, pages=[["a.example"], []], total=total
        )
        evidence = _exact(source)
        if expected is None:
            assert evidence is None
            assert len(source.ledger) == 1
            assert source.ledger[0].failed is True
            assert source.ledger[0].measured_units == 0
            assert "budget" in source.ledger[0].error.lower()
        else:
            assert evidence is not None
            assert evidence.current == expected


def test_exact_nonspam_budget_is_reserved_not_merely_checked() -> None:
    source = _exact_source(row_budget=6, pages=[["a.example"], []], total=5)
    first = _exact(source)
    assert first is not None and first.current == 4
    # The whole aggregate was claimed up front, not just the row consumed.
    assert source._exact_nonspam_rows_reserved == 5
    before = len(source.ledger)
    source._live_refdomains["rival.example"] = 6
    assert source.exact_non_spam_refdomains("rival.example") is None
    assert len(source.ledger) == before + 1
    assert source.ledger[-1].failed is True
    assert source.ledger[-1].measured_units == 0
    assert "budget" in source.ledger[-1].error.lower()


def test_exact_nonspam_cohort_admission_all_or_nothing() -> None:
    """Cohort admission is all-or-nothing for the aggregate row budget."""
    hosts = [f"rival-{i}.example" for i in range(4)]
    source = _exact_source(row_budget=1000, pages=[[]], total=250)
    for host in hosts:
        source._live_refdomains[host] = 300  # 4 * 300 = 1200 > 1000

    assert source.admit_exact_nonspam_cohort(hosts) is False
    assert source._exact_nonspam_rows_reserved == 0
    assert len(source.ledger) == 1
    assert source.ledger[0].failed is True
    assert "budget" in source.ledger[0].error.lower()

    # Now with budget exactly matching sum(R)
    source_ok = _exact_source(row_budget=1200, pages=[[]], total=250)
    for host in hosts:
        source_ok._live_refdomains[host] = 300
    assert source_ok.admit_exact_nonspam_cohort(hosts) is True
    assert source_ok._exact_nonspam_rows_reserved == 1200
    assert source_ok.ledger == []


def test_exact_nonspam_zero_total_requires_zero_vendor_calls() -> None:
    """When a subject has 0 live refdomains, exact nonspam is 0 with 0 vendor calls."""
    source = _exact_source(row_budget=100, pages=[], total=0)
    evidence = _exact(source)
    assert evidence is not None
    assert evidence.current == 0
    assert len(_refdomain_calls(source)) == 0
    assert source._exact_nonspam_rows_reserved == 0


def test_exact_nonspam_request_never_exceeds_subject_aggregate_remainder() -> None:
    """A contradictory vendor page cannot spend beyond the subject reserve."""
    first = [f"a{index:03}.example" for index in range(250)]
    contradictory = [f"b{index:03}.example" for index in range(250)]
    source = _exact_source(
        row_budget=300,
        pages=[first, contradictory, []],
        total=300,
        plan_row_cap=250,
    )

    evidence = _exact(source)
    assert evidence is not None and evidence.current == 0
    calls = _refdomain_calls(source)
    assert [call["params"]["limit"] for call in calls] == ["250", "50", "1"]
    assert sum(item.returned_rows for item in source.ledger) == 300
    assert source._exact_nonspam_rows_reserved == 300


def test_exact_nonspam_concurrent_subjects_cannot_overshoot_the_ceiling() -> None:
    """Six workers race the same ceiling with the post-lock window widened.

    The lock is instrumented so every release is followed by a real pause.
    If the balance check and the reservation are not one critical section,
    each worker reads the same stale balance during that pause and they all
    pass, over-committing the ceiling. Keeping both under one lock makes the
    pause irrelevant, so exactly the affordable number of subjects proceed.
    """
    import threading
    import time

    class _SlowReleaseLock:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> Any:
            return self._inner.__enter__()

        def __exit__(self, *exc: Any) -> Any:
            result = self._inner.__exit__(*exc)
            time.sleep(0.02)
            return result

    source = _exact_source(row_budget=1000, pages=[[]], total=250)
    source._state_lock = _SlowReleaseLock(source._state_lock)
    hosts = [f"rival-{index}.example" for index in range(6)]
    for host in hosts:
        source._live_refdomains[host] = 250

    start = threading.Barrier(len(hosts))
    admitted: list[str] = []
    admitted_lock = threading.Lock()

    def worker(host: str) -> None:
        start.wait(timeout=10)
        if source._reserve_exact_nonspam_rows(host):
            with admitted_lock:
                admitted.append(host)

    threads = [threading.Thread(target=worker, args=(host,)) for host in hosts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)

    # 1000 rows of ceiling, 250 per subject: four fit and no more.
    assert len(admitted) == 4
    assert source._exact_nonspam_rows_reserved == 1000


# --- P2-1 / P2-2: telemetry and observability -----------------------------

def test_exact_nonspam_request_shape_and_row_telemetry() -> None:
    page = [f"d{index:03d}.example" for index in range(250)]
    source = _exact_source(
        row_budget=5000, pages=[page, []], total=1000, plan_row_cap=250
    )
    assert _exact(source) is not None
    calls = _refdomain_calls(source)
    assert len(calls) == 2
    first, second = (call["params"] for call in calls)
    assert first["mode"] == "subdomains"
    assert first["history"] == "live"
    assert first["select"] == "domain"
    assert first["order_by"] == "domain:asc"
    assert first["limit"] == "250"
    assert '"is_spam"' in first["where"]
    assert '"gt"' not in first["where"]
    assert '"gt"' in second["where"]
    assert "d249.example" in second["where"]
    entries = [
        entry for entry in source.ledger
        if entry.endpoint == "refdomains-exact-nonspam"
    ]
    assert len(entries) == 2
    # A full page reports its real rows, not one row per page.
    assert entries[0].returned_rows == 250
    assert entries[0].requested_rows == 250
    assert entries[0].per_row_units == 2
    assert entries[0].modeled_units == 500
    # No vendor header present, so the modelled figure is what is measured.
    assert entries[0].measured_units == 500
    assert entries[1].returned_rows == 0
    assert entries[1].measured_units == 50


def test_exact_nonspam_actual_units_header_overrides_the_model() -> None:
    transport = FakeTransport(plan_row_cap=250)
    page = {"refdomains": [{"domain": f"d{index:03d}.example"} for index in range(250)]}
    transport.register(
        "GET",
        EXACT_PATH,
        body=page,
        headers={"x-api-units-cost-total-actual": "0", "x-api-rows": "250"},
        pred=lambda params: '"gt"' not in str(params.get("where", "")),
    )
    transport.register(
        "GET",
        EXACT_PATH,
        body={"refdomains": []},
        pred=lambda params: '"gt"' in str(params.get("where", "")),
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=date(2026, 9, 2),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )
    source._live_refdomains[EXACT_HOST] = 1000
    assert _exact(source) is not None
    first = [
        entry for entry in source.ledger
        if entry.endpoint == "refdomains-exact-nonspam"
    ][0]
    assert first.returned_rows == 250
    assert first.modeled_units == 500
    # A cached response the vendor reports as free is recorded as free.
    assert first.measured_units == 0


def _failing_exact_source(status_code: int) -> AhrefsSource:
    transport = FakeTransport()
    transport.register(
        "GET", EXACT_PATH, status_code=status_code, body={"error": "boom"}
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
        today=date(2026, 9, 2),
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=100,
    )
    source._live_refdomains[EXACT_HOST] = 10
    return source


@pytest.mark.parametrize("status_code", (400, 404, 429, 500, 503))
def test_exact_nonspam_response_failure_is_recorded_not_silent(
    status_code: int,
) -> None:
    """Fail closed without discarding a paid collection, but leave evidence.

    A wrong request shape would otherwise be indistinguishable from a subject
    that simply has no exact evidence.
    """
    source = _failing_exact_source(status_code)
    assert _exact(source) is None
    refusals = [entry for entry in source.ledger if entry.failed]
    assert len(refusals) == 1
    refusal = refusals[0]
    assert refusal.endpoint == "refdomains-exact-nonspam"
    assert refusal.status_code == status_code
    assert refusal.error
    assert refusal.measured_units == 0
    # A refused request is not a paid call and costs no units.
    assert source.paid_calls == 0
    assert source.measured_units == 0
    row = refusal.to_dict()
    assert row["status_code"] == status_code
    # Nothing secret or request-identifying is persisted.
    blob = json.dumps(row)
    for forbidden in ("where", "Authorization", "Bearer", "is_spam", "http"):
        assert forbidden not in blob


@pytest.mark.parametrize("status_code", (401, 403))
def test_exact_nonspam_credential_rejection_still_propagates(
    status_code: int,
) -> None:
    """A rejected credential is systemic; every other call would fail too."""
    with pytest.raises(SourceHttpError):
        _exact(_failing_exact_source(status_code))


def test_exact_nonspam_reserve_is_zero_when_disabled_and_bounded_when_set() -> None:
    from linkscope.preflight_evidence import exact_nonspam_reserve

    limits = RowLimits(top_pages=25, organic_keywords=25)
    baseline = estimate_collect_upper_units(
        3,
        source_row_limits=limits,
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
        auto_selection=False,
    )
    assert baseline == 6650
    for disabled in (0, None, ""):
        assert (
            exact_nonspam_reserve(
                disabled, domains=4, row_cap=250, per_row_cost=2
            )
            == 0
        )
    reserve = exact_nonspam_reserve(
        12000, domains=4, row_cap=250, per_row_cost=2
    )
    # 48 full pages of 250 at 2 units per row, plus a short and an empty
    # terminal request per subject, each billed at the 50-unit floor.
    assert reserve == 48 * 500 + 4 * 2 * 50 == 24_400
    assert baseline + reserve == 31_050 < 50_000
    assert exact_nonspam_reserve(
        12001, domains=4, row_cap=250, per_row_cost=2
    ) == 49 * 500 + 4 * 2 * 50
    six = estimate_collect_upper_units(
        6,
        source_row_limits=limits,
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
        auto_selection=False,
    ) + exact_nonspam_reserve(12000, domains=7, row_cap=250, per_row_cost=2)
    assert six < 50_000


def test_exact_nonspam_direct_sticky_refusal_sequential_and_concurrent() -> None:
    """Direct AhrefsSource sticky refusal followed by sequential and concurrent per-host
    exact calls: zero exact HTTP and truthful ledger."""
    import concurrent.futures

    hosts = [f"rival-{i}.example" for i in range(4)]

    # 1. Sequential after cohort refusal
    source_seq = _exact_source(row_budget=1000, pages=[[]], total=300)
    for host in hosts:
        source_seq._live_refdomains[host] = 300  # 4 * 300 = 1200 > 1000
    assert source_seq.admit_exact_nonspam_cohort(hosts) is False
    assert len(source_seq.ledger) == 1
    assert source_seq.ledger[0].failed is True

    for host in hosts:
        assert source_seq.exact_non_spam_refdomains(host) is None
    assert len(_refdomain_calls(source_seq)) == 0
    assert len(source_seq.ledger) == 1
    assert source_seq._exact_nonspam_rows_reserved == 0

    # 2. Concurrent after cohort refusal
    source_conc = _exact_source(row_budget=1000, pages=[[]], total=300)
    for host in hosts:
        source_conc._live_refdomains[host] = 300
    assert source_conc.admit_exact_nonspam_cohort(hosts) is False
    assert len(source_conc.ledger) == 1
    assert source_conc.ledger[0].failed is True

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(source_conc.exact_non_spam_refdomains, h) for h in hosts]
        results = [f.result() for f in futures]

    assert all(r is None for r in results)
    assert len(_refdomain_calls(source_conc)) == 0
    assert len(source_conc.ledger) == 1
    assert source_conc._exact_nonspam_rows_reserved == 0
