"""Typed source values through both adapters and the collection facade.

All expectations are declared from input evidence, not a copy of the parser.
Authored without execution; every transport is local and sockets are blocked.
"""

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
import json

import pytest

from linkscope.collect._projection import map_dofollow
from linkscope.modules.collect import collect
from linkscope.sources import base
from linkscope.sources.ahrefs import AhrefsSource, HttpResponse
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets, load_fixture

DAY = date(2026, 8, 17)
HOST = "client.example"
URL = "https://client.example/"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


class BodyTransport:
    def __init__(self, payloads):
        self.payloads = deepcopy(payloads)
        self.calls = []

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        name = path.rsplit("/", 1)[-1]
        self.calls.append((name, dict(params or {})))
        body = self.payloads[name] if name in self.payloads else load_fixture("healthy", name)
        return HttpResponse(status_code=200, headers={}, body=deepcopy(body))


def _source(kind, payloads):
    if kind == "fixture":
        source = FixtureSource("healthy", today=DAY)
        source._cache.update(deepcopy(payloads))
        return source, None
    transport = BodyTransport(payloads)
    return AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, today=DAY,
        retries=0, clock=lambda: 0.0, sleep=lambda seconds: None,
    ), transport


@pytest.mark.parametrize("kind", ["fixture", "ahrefs"])
@pytest.mark.parametrize("flag", [None, 0, 1, "true", "false", [], {}])
def test_nonboolean_flags_are_unknown_not_nofollow(kind, flag):
    source, _ = _source(kind, {"all-backlinks": {"backlinks": [
        {"is_dofollow": True}, {"is_dofollow": False}, {"is_dofollow": flag},
    ]}})
    sample = source.dofollow_sample("https://www.client.example/path", limit=7)
    assert sample == base.DofollowSample(
        HOST, 1, 1, 2, 0.5, "50%/50%", partial=True, sampled=3, requested_limit=7,
    )
    assert type(sample) is base.DofollowSample
    assert type(sample).__module__ == "linkscope.sources.base"
    assert map_dofollow(sample) == {
        "available": False, "dofollow_count": 1, "nofollow_count": 1, "sample_size": 2,
    }


@pytest.mark.parametrize("kind", ["fixture", "ahrefs"])
def test_all_unknown_rows_do_not_invent_a_nofollow_population(kind):
    source, _ = _source(kind, {"all-backlinks": {"backlinks": [None, {}, {"is_dofollow": None}]}})
    sample = source.dofollow_sample(HOST, limit=7)
    assert sample == base.DofollowSample(
        HOST, 0, 0, 0, None, "0%/0%", partial=True, sampled=3, requested_limit=7,
    )
    assert map_dofollow(sample) == {
        "available": False, "dofollow_count": 0, "nofollow_count": 0, "sample_size": 3,
    }


@pytest.mark.parametrize("flags,dofollow,nofollow,share,formatted", [
    ([], 0, 0, None, "0%/0%"),
    ([False], 0, 1, 0.0, "0%/100%"),
    ([True], 1, 0, 1.0, "100%/0%"),
    ([True, False, True, False, True], 3, 2, 0.6, "60%/40%"),
])
def test_valid_sample_arithmetic_and_empty_semantics_are_unchanged(flags, dofollow, nofollow, share, formatted):
    rows = [{"is_dofollow": flag} for flag in flags]
    saved = deepcopy(rows)
    sample = base.build_dofollow_sample(rows, HOST, requested_limit=9)
    assert sample == base.DofollowSample(
        HOST, dofollow, nofollow, len(flags), share, formatted,
        sampled=len(flags), requested_limit=9,
    )
    assert rows == saved


BAD_FLOATS = [
    pytest.param(float("nan"), id="float-nan"),
    pytest.param(float("inf"), id="float-inf"),
    pytest.param(float("-inf"), id="float-negative-inf"),
    pytest.param("NaN", id="text-nan"),
    pytest.param("Infinity", id="text-inf"),
    pytest.param(Decimal("Infinity"), id="decimal-inf"),
    pytest.param(10 ** 10000, id="overflowing-integer"),
]


@pytest.mark.parametrize("value", BAD_FLOATS)
def test_source_float_boundary_covers_rows_and_preserves_presence_flags(value):
    assert base.as_float(value) is None
    assert base.parse_top_page({"url": URL, "ur": value}) == base.TopPage(URL)
    assert base.parse_organic_competitor({"domain": HOST, "domain_rating": value}) == base.OrganicCompetitor(HOST)
    assert base.parse_referring_domain({"domain": HOST, "domain_rating": value}) == base.ReferringDomain(HOST)
    assert base.parse_classification_backlink(
        {"domain_rating_source": value}, base.CLASSIFICATION_FIELDS,
    ).domain_rating_source is None
    # This established partial flag describes presence, not conversion success.
    assert base.parse_domain_rating({"domain_rating": {"domain_rating": value}}, HOST, DAY) == base.DomainRating(HOST, DAY, None)


@pytest.mark.parametrize("value,expected", [
    (None, None), (False, None), (True, 1.0), (0, 0.0), (-3, -3.0),
    ("17.5", 17.5), (Decimal("17.5"), 17.5), ("bad", None),
])
def test_finite_and_legacy_boolean_float_coercion_stays_unchanged(value, expected):
    assert base.as_float(value) == expected


def test_source_float_keeps_unrelated_exception_identity():
    primary = RuntimeError("conversion provider failed")

    class Broken:
        def __float__(self):
            raise primary

    with pytest.raises(RuntimeError) as caught:
        base.as_float(Broken())
    assert caught.value is primary


@pytest.mark.parametrize("kind", ["fixture", "ahrefs"])
@pytest.mark.parametrize("value", BAD_FLOATS)
def test_nonfinite_homepage_uses_existing_history_fallback(kind, value):
    source, transport = _source(kind, {
        "top-pages": {"pages": [{"url": URL, "ur": value}]},
        "url-rating-history": {"url_ratings": [{"url_rating": 17.5}, {"url_rating": value}]},
    })
    assert source.homepage_url_rating(HOST, on=DAY) == base.HomepageUrlRating(
        HOST, DAY, 17.5, "url_rating_history", True, url=URL,
    )
    if transport is not None:
        assert [name for name, _ in transport.calls] == ["top-pages", "url-rating-history"]
        assert source.paid_calls == 2
        assert [entry.endpoint for entry in source.ledger] == ["top-pages", "url-rating-history"]


def test_valid_later_homepage_wins_without_history_or_sorting_rows():
    pages = [{"url": URL, "ur": float("nan")}, {"url": "http://www.client.example/", "ur": 9}]
    source, transport = _source("ahrefs", {"top-pages": {"pages": pages}})
    result = source.homepage_url_rating(HOST, on=DAY)
    assert result.url_rating == 9.0 and result.source == "top_pages"
    assert result.url == pages[1]["url"] and not result.extra_history_call
    assert [name for name, _ in transport.calls] == ["top-pages"]


def _form():
    return {
        "geography": {"country_code": "US", "price_geo": "tier1"},
        "currency": "USD", "vertical": "standard", "horizon_months": 12, "monotonicity": True,
    }


def _collect(source):
    return collect(
        HOST, RIVALS, _form(), source=source, ahrefs_date=DAY,
        now=datetime(2026, 8, 17, tzinfo=timezone.utc), run_id="nav-c-source-values",
    )


@pytest.mark.parametrize("value", BAD_FLOATS)
def test_ancillary_source_values_cannot_leak_nonstandard_json_to_raw(value):
    source, _ = _source("fixture", {
        "domain-rating": {"domain_rating": {"domain_rating": value}},
        "top-pages": {"pages": [{"url": URL, "ur": value}]},
        "url-rating-history": {"url_ratings": [{"url_rating": 17.5}]},
        "all-backlinks": {"backlinks": [{
            "url_from": "https://donor.example/a", "root_name_source": "donor.example",
            "is_dofollow": True, "domain_rating_source": value,
        }]},
    })
    result = _collect(source)
    assert result.document is not None
    client = result.document["client"]
    assert client["top_pages"] == [{"url": URL}]
    assert client["metrics"]["url_rating"]["value"] == 17.5
    assert "domain_rating_source" not in client["donors"][0]
    assert json.loads(json.dumps(result.document, allow_nan=False)) == result.document


def test_classification_and_fallback_agree_about_an_unknown_flag():
    rows = [
        {"url_from": "https://one.example/a", "root_name_source": "one.example", "is_dofollow": True},
        {"url_from": "https://two.example/a", "root_name_source": "two.example", "is_dofollow": None},
    ]

    class FallbackFixture(FixtureSource):
        def classification_backlinks(self, target, *, fields=None, limit=None):
            return ()

    classification = FixtureSource("healthy", today=DAY)
    fallback = FallbackFixture("healthy", today=DAY)
    for source in (classification, fallback):
        source._cache["all-backlinks"] = {"backlinks": deepcopy(rows)}
    classified = _collect(classification)
    sampled = _collect(fallback)
    assert classified.document is not None and sampled.document is not None
    expected = {"available": False, "dofollow_count": 1, "nofollow_count": 0, "sample_size": 1}
    assert classified.document["client"]["metrics"]["dofollow_sample"] == expected
    assert sampled.document["client"]["metrics"]["dofollow_sample"] == expected
