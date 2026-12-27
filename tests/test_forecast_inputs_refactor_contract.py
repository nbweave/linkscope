# -*- coding: utf-8 -*-
"""Characterize the competitor dialects and assortment precedence in forecast inputs.

Characterization tests locking behavior that ``linkscope/forecast/inputs.py`` has
today, so a later extraction inside ``_iter_competitors`` or
``_resolve_assortment`` cannot silently move a client-visible observation.
Two properties here are load-bearing and easy to "clean up" by accident:

* Yield order of the competitor dialects reaches the client-facing age
  diagnostic, because the domains whose age cannot be parsed are joined into a
  sentence by :func:`linkscope.forecast.diagnostics.age_missing_detail`.
* :func:`_subject_pages_from_body` chains its two lookups with ``or``, so a
  genuine zero reads as absent rather than as zero.

These cases are deliberately few and non-overlapping: each one fails for a
distinct reason. Exhaustive dialect coverage is the job of the differential
oracle run against the base revision, not of this file. Everything is driven
through ``resolve_inputs`` so the tests keep holding if the seam moves again.
"""

from __future__ import annotations

from typing import Any

import pytest

from linkscope.forecast.diagnostics import age_missing_detail
from linkscope.forecast.inputs import resolve_inputs
from linkscope.forecast.models import ForecastFailed, ForecastSettings


CFG = ForecastSettings()


def _metrics(traffic: float, donors: float, **extra: Any) -> dict[str, Any]:
    return {"url_traffic": traffic, "referring_domains": donors, **extra}


def _client(**extra: Any) -> dict[str, Any]:
    return {"domain": "client.com", "metrics": _metrics(50.0, 5.0), **extra}


def _resolve(analysis: dict[str, Any], tariffs: dict[str, Any] | None = None):
    return resolve_inputs(analysis, tariffs if tariffs is not None else {}, CFG)


def _pages_analysis(**bag: Any) -> dict[str, Any]:
    return {
        "forecast_inputs": {
            "client_organic_traffic": 100.0,
            "average_competitor_organic_traffic": 500.0,
            "client_donors": 10.0,
            "average_competitor_donors": 50.0,
            **bag,
        }
    }


# --- competitor dialects ---------------------------------------------------


def test_mapping_dialect_yield_order_reaches_the_age_diagnostic() -> None:
    """Insertion order, not sorted order, and it is visible to the client."""
    analysis = {
        "competitors": {
            "z.com": {"metrics": _metrics(100.0, 10.0), "age_years": None},
            "a.com": {"metrics": _metrics(300.0, 30.0), "age_years": 6.0},
            "m.com": {"metrics": _metrics(200.0, 20.0), "domain_age": "junk"},
        },
        "client": _client(age_years=2.0),
        "forecast_inputs": {},
    }
    resolved = _resolve(analysis)
    assert resolved.age_excluded == ("z.com", "m.com")
    assert "domain age unavailable for z.com, m.com" in age_missing_detail(resolved)


def test_list_of_mapping_dialect_keeps_order_and_prefers_domain_over_host() -> None:
    analysis = {
        "competitors": [
            {"domain": "first.com", "host": "ignored-1.com",
             "metrics": _metrics(100.0, 10.0), "age_years": None},
            {"domain": "second.com", "host": "ignored-2.com",
             "metrics": _metrics(300.0, 30.0), "age_years": 6.0},
            {"host": "third-by-host.com", "metrics": _metrics(200.0, 20.0), "age_years": None},
        ],
        "client": _client(age_years=2.0),
        "forecast_inputs": {},
    }
    resolved = _resolve(analysis)
    assert resolved.age_excluded == ("first.com", "third-by-host.com")


def test_malformed_competitor_entries_are_skipped_or_coerced() -> None:
    """A junk list item vanishes; a non-mapping body becomes an empty body."""
    as_list = {
        "competitors": [1, None, ["nested"], {"domain": "kept.com", "metrics": _metrics(300.0, 30.0)}],
        "client": _client(),
        "forecast_inputs": {},
    }
    assert _resolve(as_list).mean_traffic == pytest.approx(300.0)

    as_mapping = {
        "competitors": {"junk.com": "not-a-mapping", "kept.com": {"metrics": _metrics(300.0, 30.0)}},
        "client": _client(),
        "forecast_inputs": {},
    }
    assert _resolve(as_mapping).mean_traffic == pytest.approx(300.0)

    # The metrics dialect drops a non-mapping row outright rather than
    # yielding it with an empty body, unlike the mapping dialect above.
    as_metrics = {
        "metrics": {"junk.com": "not-a-mapping", "kept.com": _metrics(300.0, 30.0)},
        "forecast_inputs": {"client_organic_traffic": 50.0, "client_donors": 5.0},
    }
    assert _resolve(as_metrics).mean_traffic == pytest.approx(300.0)


def test_list_of_string_dialect_borrows_the_matching_metrics_row() -> None:
    analysis = {
        "competitors": ["a.com", "b.com", "absent.com"],
        "metrics": {"a.com": _metrics(100.0, 10.0), "b.com": _metrics(300.0, 30.0),
                    "absent.com": "not-a-mapping"},
        "client": _client(),
        "forecast_inputs": {},
    }
    # "absent.com" has no usable metrics row and drops out of the average.
    assert _resolve(analysis).mean_traffic == pytest.approx(200.0)


def test_metrics_dialect_filters_the_client_row() -> None:
    analysis = {
        "metrics": {"client.com": _metrics(50.0, 5.0), "a.com": _metrics(100.0, 10.0),
                    "b.com": _metrics(300.0, 30.0)},
        "client": "client.com",
        "forecast_inputs": {},
    }
    resolved = _resolve(analysis)
    assert resolved.current == pytest.approx(50.0)
    # The client's own row must not inflate the competitor mean.
    assert resolved.mean_traffic == pytest.approx(200.0)


def test_mapping_client_does_not_borrow_its_metrics_row_unlike_a_string_client() -> None:
    """A bare ``{"domain": ...}`` client is not resolved against ``metrics``."""
    metrics = {"client.com": _metrics(50.0, 5.0), "a.com": _metrics(100.0, 10.0)}
    assert _resolve({"metrics": dict(metrics), "client": "client.com",
                     "forecast_inputs": {}}).current == pytest.approx(50.0)

    with pytest.raises(ForecastFailed) as excinfo:
        _resolve({"metrics": dict(metrics), "client": {"domain": "client.com"},
                  "forecast_inputs": {}})
    assert str(excinfo.value) == (
        "client current organic traffic is missing; forecast cannot run"
    )


def test_an_empty_competitors_list_short_circuits_the_metrics_block() -> None:
    """The dialects are mutually exclusive; an empty list is still a decision.

    No competitor average is supplied in the bag, so if the empty list fell
    through to ``metrics`` the mean would resolve instead of failing.
    """
    analysis = {
        "competitors": [],
        "metrics": {"a.com": _metrics(100.0, 10.0)},
        "forecast_inputs": {"client_organic_traffic": 50.0, "client_donors": 5.0},
    }
    with pytest.raises(ForecastFailed) as excinfo:
        _resolve(analysis)
    assert str(excinfo.value) == (
        "competitor average organic traffic is missing; forecast cannot run"
    )


# --- assortment precedence -------------------------------------------------


def test_explicit_assortment_ratio_wins_but_an_unavailable_one_falls_through() -> None:
    explicit = _pages_analysis(assortment_ratio=2.0, client_indexed_pages=10.0,
                               average_competitor_indexed_pages=5.0)
    resolved = _resolve(explicit)
    assert (resolved.assortment_d, resolved.pages_missing) == (2.0, False)

    unavailable = _pages_analysis(assortment_ratio={"available": False, "value": 9.0},
                                  client_indexed_pages=10.0,
                                  average_competitor_indexed_pages=5.0)
    fallen_through = _resolve(unavailable)
    # Falls through to pages, which happen to give the same 2.0 by a different route.
    assert (fallen_through.assortment_d, fallen_through.pages_missing) == (2.0, False)


def test_zero_or_missing_pages_report_missing_instead_of_dividing() -> None:
    zero_mean = _pages_analysis(client_indexed_pages=10.0, average_competitor_indexed_pages=0.0)
    assert (_resolve(zero_mean).assortment_d, _resolve(zero_mean).pages_missing) == (None, True)

    no_client = _pages_analysis(average_competitor_indexed_pages=5.0)
    assert (_resolve(no_client).assortment_d, _resolve(no_client).pages_missing) == (None, True)


def test_a_competitor_with_zero_indexed_pages_reads_as_absent() -> None:
    """The ``or`` chain in ``_subject_pages_from_body`` treats a real 0 as no data."""
    dropped = _pages_analysis(client_indexed_pages=10.0)
    dropped["competitors"] = [{"domain": "a.com", "indexed_pages": 0.0}]
    assert (_resolve(dropped).assortment_d, _resolve(dropped).pages_missing) == (None, True)

    falls_through = _pages_analysis(client_indexed_pages=10.0)
    falls_through["competitors"] = [{"domain": "a.com", "indexed_pages": 0.0, "pages": 5.0}]
    assert _resolve(falls_through).assortment_d == pytest.approx(2.0)


def test_listed_competitor_pages_are_only_a_fallback_for_an_empty_sweep() -> None:
    ignored = _pages_analysis(client_indexed_pages=10.0,
                              competitor_indexed_pages={"a.com": 100.0})
    ignored["competitors"] = [{"domain": "a.com", "indexed_pages": 5.0}]
    # The subject sweep found a value, so the listed map is not consulted.
    assert _resolve(ignored).assortment_d == pytest.approx(2.0)

    used = _pages_analysis(client_indexed_pages=10.0,
                           competitor_indexed_pages={"a.com": 5.0, "b.com": 15.0, "bad.com": "x"})
    # Mean of the two parseable plain numbers is 10.0.
    assert _resolve(used).assortment_d == pytest.approx(1.0)

    # The listed map holds plain numbers; a metric object is not unwrapped here.
    metric_object = _pages_analysis(
        client_indexed_pages=10.0,
        competitor_indexed_pages={"a.com": {"available": True, "value": 5.0}},
    )
    assert _resolve(metric_object).pages_missing is True
