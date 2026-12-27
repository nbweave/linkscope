"""Contract oracles for the manual dialect through real FixtureSource methods.

Expected records are declared independently of the private projection owner.
These tests do not import that owner or duplicate its implementation.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from linkscope.budget.units import RowLimits
from linkscope.sources import base, fixture
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 9, 12)
PAST = date(2025, 9, 12)
HOST = "client.example"
TARGET = "https://www.client.example/path"


@pytest.fixture(autouse=True)
def _no_network():
    with block_sockets():
        yield


def _source(tmp_path: Path, row: dict[str, Any] | None) -> FixtureSource:
    path = tmp_path / "manual.json"
    path.write_text(
        json.dumps({"domains": {} if row is None else {HOST: row},
                    "competitors": ["z.example", "a.example"]}),
        encoding="utf-8",
    )
    return FixtureSource.from_manual_example(
        path, today=DAY, row_limits=RowLimits(dofollow_backlinks=7),
    )


def test_manual_zero_and_signed_growth_keep_record_identity(tmp_path):
    source = _source(tmp_path, {
        "domain_rating": 0, "url_rating": 0, "url_traffic": 0, "keywords": 0,
        "backlinks": 0, "referring_domains": 0,
        "links_growth": -7, "referring_domains_growth": -3,
        "dofollow_share": 0, "dofollow_nofollow": "0%/100%",
        "referring_domains_non_spam": 0,
    })
    before = deepcopy(source._raw)
    dr = source.domain_rating(TARGET)
    organic = source.organic_metrics(TARGET)
    homepage = source.homepage_url_rating(TARGET)
    pair = source.backlink_stats(TARGET)
    sample = source.dofollow_sample(TARGET)
    assert dr == base.DomainRating(HOST, DAY, 0.0)
    assert organic == base.OrganicMetrics(HOST, DAY, 0, 0)
    assert homepage == base.HomepageUrlRating(
        HOST, DAY, 0.0, "manual_example", False, url=f"https://{HOST}/",
    )
    assert pair == base.BacklinkStatsPair(
        today=base.BacklinkStats(HOST, DAY, 0, 0),
        year_ago=base.BacklinkStats(HOST, PAST, 7, 3),
    )
    assert pair.links_growth == -7
    assert pair.domains_growth == -3
    assert sample == base.DofollowSample(
        HOST, 0, 0, 0, 0.0, "0%/100%", requested_limit=7,
    )
    for record, record_type in (
        (dr, base.DomainRating), (organic, base.OrganicMetrics),
        (homepage, base.HomepageUrlRating), (pair, base.BacklinkStatsPair),
        (pair.today, base.BacklinkStats), (sample, base.DofollowSample),
    ):
        assert type(record) is record_type
        assert record_type.__module__ == "linkscope.sources.base"
    assert fixture.BacklinkStats is base.BacklinkStats
    assert fixture.as_float is base.as_float
    assert source._raw == before


@pytest.mark.parametrize("row", [None, {}])
def test_missing_manual_subject_or_fields_are_not_zero_metrics(tmp_path, row):
    source = _source(tmp_path, row)
    assert source.domain_rating(HOST) == base.DomainRating(HOST, DAY, None, partial=True)
    assert source.organic_metrics(HOST) == base.OrganicMetrics(
        HOST, DAY, None, None, partial=True,
    )
    assert source.homepage_url_rating(HOST) == base.HomepageUrlRating(
        HOST, DAY, 0.0, "missing", False, url=f"https://{HOST}/", partial=True,
    )
    pair = source.backlink_stats(HOST)
    assert pair.today.live is pair.today.live_refdomains is None
    assert pair.year_ago.live is pair.year_ago.live_refdomains is None
    assert pair.today.partial and pair.year_ago.partial
    assert pair.links_growth is pair.domains_growth is None
    assert source.dofollow_sample(HOST).partial is True
    assert source.exact_non_spam_refdomains(HOST) is None


@pytest.mark.parametrize("value", [None, "not-a-number"])
def test_present_unparseable_manual_fields_keep_legacy_presence_flags(tmp_path, value):
    source = _source(tmp_path, {
        "domain_rating": value, "url_rating": value,
        "url_traffic": value, "keywords": value,
        "backlinks": value, "referring_domains": value,
    })
    # Partial flags historically describe field presence, not conversion success.
    assert source.domain_rating(HOST) == base.DomainRating(HOST, DAY, None)
    assert source.organic_metrics(HOST) == base.OrganicMetrics(HOST, DAY, None, None)
    assert source.homepage_url_rating(HOST) == base.HomepageUrlRating(
        HOST, DAY, 0.0, "missing", False, url=f"https://{HOST}/",
    )
    pair = source.backlink_stats(HOST)
    assert pair.today.partial is False
    assert pair.year_ago.partial is True
    assert pair.links_growth is pair.domains_growth is None


@pytest.mark.parametrize(
    ("growth", "past", "difference"), [(None, None, None), (0, 12, 0), (5, 7, 5), (-5, 17, -5)],
)
def test_manual_growth_is_not_clipped_or_invented(tmp_path, growth, past, difference):
    source = _source(tmp_path, {
        "backlinks": 12, "referring_domains": 12,
        "links_growth": growth, "referring_domains_growth": growth,
    })
    explicit_past = date(2020, 2, 29)
    pair = source.backlink_stats(HOST, today="2026-01-01", year_ago=explicit_past)
    assert pair.today.on == date(2026, 1, 1)
    assert pair.year_ago.on == explicit_past
    assert pair.year_ago.live == pair.year_ago.live_refdomains == past
    assert pair.links_growth == pair.domains_growth == difference


@pytest.mark.parametrize("limit", [-1, 0, 1, 1000, None])
@pytest.mark.parametrize("share", [0, 0.6, 1, None])
def test_declared_share_never_becomes_a_sample(tmp_path, limit, share):
    source = _source(tmp_path, {"dofollow_share": share, "dofollow_nofollow": "declared"})
    sample = source.dofollow_sample(HOST, limit=limit)
    assert sample.dofollow_share == share
    assert sample.formatted == "declared"
    assert sample.dofollow == sample.nofollow == sample.total == sample.sampled == 0
    assert sample.partial is (share is None)
    assert sample.requested_limit == (7 if limit is None else limit)


@pytest.mark.parametrize("formatted", [None, 0, [], {}])
def test_manual_non_text_format_uses_existing_fallback(tmp_path, formatted):
    sample = _source(tmp_path, {"dofollow_nofollow": formatted}).dofollow_sample(HOST)
    assert sample.formatted == "0%/0%"
    assert sample.partial is True


def test_manual_dialect_does_not_load_vendor_rows_or_infer_population_history(
    tmp_path, monkeypatch,
):
    source = _source(tmp_path, {
        "referring_domains_non_spam": 4,
        "referring_domains_non_spam_year_ago": 3,
        "referring_domains": 10, "referring_domains_growth": 2,
        "dofollow_share": 0.6,
    })

    def forbidden(*args, **kwargs):
        raise AssertionError("manual fixture tried to load vendor data")

    monkeypatch.setattr(fixture, "load_fixture", forbidden)
    source.domain_rating(HOST)
    source.organic_metrics(HOST)
    source.homepage_url_rating(HOST)
    source.backlink_stats(HOST)
    source.dofollow_sample(HOST)
    assert source.top_pages(HOST) == source.anchors(HOST) == source.referring_domains(HOST) == ()
    assert source.organic_keywords(HOST, country="us") == ()
    assert source.classification_backlinks(HOST) == ()
    assert [r.domain for r in source.organic_competitors(HOST, country="us")] == [
        "z.example", "a.example",
    ]
    assert source.exact_non_spam_refdomains(HOST) == base.ExactNonSpamRefdomains(
        HOST, 4, None, "manual_example_declared",
    )
    assert source.limits_and_usage().remaining is None
    with pytest.raises(base.SourceError, match="limits-and-usage is incomplete"):
        source.preflight(3)


def test_manual_parser_can_replace_record_constructor_at_use_time(tmp_path, monkeypatch):
    source = _source(tmp_path, {"domain_rating": 9})
    events = []
    original = base.DomainRating

    def construct(**kwargs):
        events.append(("construct", kwargs["domain_rating"]))
        return original(**kwargs)

    def parse(value):
        events.append(("parse", value))
        monkeypatch.setattr(fixture, "DomainRating", construct)
        return 17.0

    monkeypatch.setattr(fixture, "as_float", parse)
    assert source.domain_rating(HOST) == original(HOST, DAY, 17.0)
    assert events == [("parse", 9), ("construct", 17.0)]


def test_manual_pair_resolves_each_numeric_callback_when_used(tmp_path, monkeypatch):
    source = _source(tmp_path, {
        "backlinks": 20, "referring_domains": 8,
        "links_growth": 7, "referring_domains_growth": 3,
    })
    seen = []

    def later(value):
        seen.append(("later", value))
        return 0

    def first(value):
        seen.append(("first", value))
        monkeypatch.setattr(fixture, "as_int", later)
        return 20

    monkeypatch.setattr(fixture, "as_int", first)
    pair = source.backlink_stats(HOST)
    assert seen == [("first", 20), ("later", 8), ("later", 7), ("later", 3)]
    assert pair.today.live == pair.year_ago.live == 20
    assert pair.today.live_refdomains == pair.year_ago.live_refdomains == 0


def test_manual_instance_override_seams_remain_in_the_public_entrypoints(tmp_path, monkeypatch):
    source = _source(tmp_path, {})
    sentinel = object()
    seen = []

    def pair(host, day, past):
        seen.append((host, day, past))
        return sentinel

    def sample(host, requested):
        seen.append((host, requested))
        return sentinel

    monkeypatch.setattr(source, "_manual_backlink_pair", pair)
    monkeypatch.setattr(source, "_manual_dofollow", sample)
    assert source.backlink_stats(TARGET) is sentinel
    assert source.dofollow_sample(TARGET, limit=0) is sentinel
    assert seen == [(HOST, DAY, PAST), (HOST, 0)]
