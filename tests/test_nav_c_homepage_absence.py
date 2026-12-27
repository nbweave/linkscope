"""A missing homepage rating is not a measured zero. Authored, unexecuted."""

from datetime import date, datetime, timezone

import pytest

from linkscope.collect._projection import homepage_metric
from linkscope.modules.collect import collect
from linkscope.sources.base import HomepageUrlRating, resolve_homepage_ur
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 8, 17)
HOST = "client.example"
URL = "https://client.example/"


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


@pytest.mark.parametrize("pages,history,expected", [
    ([], [], None),
    ([{"url": URL}], [], None),
    ([{"url": URL, "ur": None}], [], None),
    ([{"url": URL, "ur": "bad"}], [], None),
    ([{"url": URL, "ur": float("inf")}], [], None),
    ([{"url": URL, "ur": 0}], [], 0.0),
    ([{"url": URL, "ur": None}], [{"url_rating": 0}], 0.0),
    ([{"url": URL, "ur": None}], [{"url_rating": 17.5}], 17.5),
])
def test_shared_resolver_preserves_the_difference_between_absence_and_zero(pages, history, expected):
    rating = resolve_homepage_ur(pages, history, HOST, DAY, history_fetched=True)
    metric, url = homepage_metric(rating)
    if expected is None:
        assert metric == {"available": False, "value": None, "absence_reason": "API_PARTIAL_DATA"}
    else:
        assert metric == {"available": True, "value": expected}
    assert url == rating.url
    assert rating.extra_history_call is True


def test_nonzero_partial_metric_keeps_existing_projection_semantics():
    rating = HomepageUrlRating(HOST, DAY, 17.5, "top_pages", False, URL, partial=True)
    assert homepage_metric(rating) == ({"available": True, "value": 17.5}, URL)


@pytest.mark.parametrize("value", [None, "bad", float("nan"), float("inf")])
def test_public_collect_does_not_promote_an_unavailable_ur_on_repeated_reads(value):
    source = FixtureSource("healthy", today=DAY)
    source._cache.update({
        "top-pages": {"pages": [{"url": URL, "ur": value}]},
        "url-rating-history": {"url_ratings": []},
    })

    def run():
        return collect(
            HOST, ("rival-a.example", "rival-b.example", "rival-c.example"),
            {"geography": {"country_code": "US", "price_geo": "tier1"},
             "currency": "USD", "vertical": "standard", "horizon_months": 12,
             "monotonicity": True},
            source=source, ahrefs_date=DAY,
            now=datetime(2026, 8, 17, tzinfo=timezone.utc), run_id="nav-c-homepage-absence",
        )

    first, second = run(), run()
    assert first.document is not None
    assert first.document["client"]["metrics"]["url_rating"] == {
        "available": False, "value": None, "absence_reason": "API_PARTIAL_DATA",
    }
    assert second.document == first.document
    assert second.call_log == first.call_log
    assert second.diagnostics == first.diagnostics
