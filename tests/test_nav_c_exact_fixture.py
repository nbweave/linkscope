"""Declared fixture populations must survive integer conversion losslessly.

Real FixtureSource entrypoints, in-memory synthetic bodies and no temporary
files. These tests were authored but not executed in the navigation experiment.
"""

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from linkscope.modules.collect import collect
from linkscope.sources import base, fixture
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 8, 17)
HOST = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


def _source(kind, current, historical=None):
    source = FixtureSource("healthy", today=DAY)
    if kind == "manual":
        source.case = "manual_example"
        source._raw = {"domains": {HOST: {
            "referring_domains_non_spam": current,
            "referring_domains_non_spam_year_ago": historical,
        }}}
    else:
        source._cache["exact-non-spam-refdomains"] = {
            "basis": "exact_population", "current": current,
            "year_ago": historical, "source": "synthetic_fixture_declared",
        }
    return source


@pytest.mark.parametrize("kind", ["manual", "recorded"])
@pytest.mark.parametrize("value", [True, False, 1.9, -0.5, Decimal("2.1")])
def test_non_count_values_cannot_be_promoted_to_exact_current(kind, value):
    source = _source(kind, value)
    with pytest.raises(base.SourceError, match="exact non-spam current"):
        source.exact_non_spam_refdomains(HOST)


@pytest.mark.parametrize("value", [True, False, 1.9, -0.5, Decimal("2.1")])
def test_non_count_history_cannot_be_promoted_to_an_exact_growth_input(value):
    source = _source("recorded", 8, value)
    with pytest.raises(base.SourceError, match="exact non-spam year_ago"):
        source.exact_non_spam_refdomains(HOST)


@pytest.mark.parametrize("kind", ["manual", "recorded"])
@pytest.mark.parametrize("value,expected", [(0, 0), ("2", 2), (2.0, 2), (Decimal("2.0"), 2)])
def test_existing_lossless_dialects_and_record_paths_remain(kind, value, expected):
    source = _source(kind, value, 0)
    evidence = source.exact_non_spam_refdomains("https://www.client.example/path")
    assert evidence == base.ExactNonSpamRefdomains(
        HOST, expected, None if kind == "manual" else 0,
        "manual_example_declared" if kind == "manual" else "synthetic_fixture_declared",
    )
    assert type(evidence) is base.ExactNonSpamRefdomains
    assert type(evidence).__module__ == "linkscope.sources.base"


@pytest.mark.parametrize("value", [None, "bad", float("nan"), float("inf")])
def test_missing_or_unparseable_current_retains_each_dialects_absence_policy(value):
    assert _source("manual", value).exact_non_spam_refdomains(HOST) is None
    with pytest.raises(base.SourceError, match="has no current value"):
        _source("recorded", value).exact_non_spam_refdomains(HOST)


def test_manual_history_is_still_not_inferred_or_imported():
    source = _source("manual", 8, True)
    assert source.exact_non_spam_refdomains(HOST).year_ago is None
    assert source._cache == {}


@pytest.mark.parametrize("kind", ["manual", "recorded"])
def test_negative_integer_validation_is_still_owned_by_the_evidence_record(kind):
    with pytest.raises(ValueError, match="non-negative"):
        _source(kind, -1).exact_non_spam_refdomains(HOST)


def test_callback_and_constructor_bindings_are_resolved_in_use_order(monkeypatch):
    source = _source("recorded", "8", "3")
    events = []
    record_type = base.ExactNonSpamRefdomains

    def construct(**kwargs):
        events.append(("construct", kwargs["current"], kwargs["year_ago"]))
        return record_type(**kwargs)

    def second(value):
        events.append(("second", value))
        monkeypatch.setattr(fixture, "ExactNonSpamRefdomains", construct)
        return 3

    def first(value):
        events.append(("first", value))
        monkeypatch.setattr(fixture, "as_int", second)
        return 8

    monkeypatch.setattr(fixture, "as_int", first)
    assert source.exact_non_spam_refdomains(HOST) == record_type(
        HOST, 8, 3, "synthetic_fixture_declared",
    )
    assert events == [("first", "8"), ("second", "3"), ("construct", 8, 3)]


def test_rejected_declaration_does_not_poison_a_later_read():
    source = _source("recorded", True, 0)
    original = deepcopy(source._cache)
    with pytest.raises(base.SourceError):
        source.exact_non_spam_refdomains(HOST)
    assert source._cache == original
    source._cache["exact-non-spam-refdomains"]["current"] = 8
    assert source.exact_non_spam_refdomains(HOST) == base.ExactNonSpamRefdomains(
        HOST, 8, 0, "synthetic_fixture_declared",
    )


def test_non_count_exact_fixture_fails_collection_without_a_raw_document():
    source = _source("recorded", True, 0)
    result = collect(
        HOST, RIVALS,
        {"geography": {"country_code": "US", "price_geo": "tier1"},
         "currency": "USD", "vertical": "standard", "horizon_months": 12,
         "monotonicity": True},
        source=source, ahrefs_date=DAY,
        now=datetime(2026, 8, 17, tzinfo=timezone.utc), run_id="nav-c-exact-fixture",
    )
    assert result.document is None
    assert not result.ok
    assert "exact non-spam current" in result.error
