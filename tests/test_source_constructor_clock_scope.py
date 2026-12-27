# -*- coding: utf-8 -*-
"""The constructor clock is a library convenience, not a collection input.

Every date-taking source method is called by the collection layer with an
explicit day: ``linkscope/collect/_admission.py`` derives ``on`` from ``ahrefs_date``
or its injected clock and ``linkscope/collect/_subjects.py`` passes it to each call,
so a ``FixtureSource(today=...)`` constructor clock cannot move a pipeline
result. The pipeline also never calls ``MetricSource.preflight``; it evaluates
the budget gate directly with the same explicit day.

That is why ``linkscope.pipeline.manifest.source_descriptor`` does not record the
clock. An input that cannot change a run's output does not belong in a durable
resume identity, and adding it would change the stored identity of a clocked
source for no safety benefit.

These tests pin that premise rather than the conclusion. If a later change makes
a source consult its constructor clock during a collection, the first test here
fails, and the manifest question must then be reopened rather than assumed
settled.

Offline only: no socket is opened and no API key is read.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any, Iterator

import pytest

from linkscope.collect import _admission
from linkscope.modules.collect import collect
from linkscope.pipeline.manifest import source_descriptor
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")
NOW = datetime(2026, 9, 12, 10, 0, 0, tzinfo=timezone.utc)
# Deliberately far from the real system date and from each other, so an
# accidental dependence on either clock shows up as a difference.
CLOCKS = (None, date(2020, 1, 1), date(2100, 6, 1))


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _form() -> dict[str, Any]:
    return {
        "domain": CLIENT,
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "language_code": "en",
        "horizon_months": 12,
        "monotonicity": True,
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "remaining_units": 1_000_000_000,
        "n_competitors": 3,
    }


def _document(clock: date | None, ahrefs_date: date | None) -> str:
    result = collect(
        CLIENT,
        list(RIVALS3),
        _form(),
        source=FixtureSource(today=clock),
        run_id="clock-scope",
        ahrefs_date=ahrefs_date,
        now=NOW,
    )
    assert result.ok, result
    return json.dumps(result.document, sort_keys=True, ensure_ascii=False)


@pytest.mark.parametrize("ahrefs_date", [date(2026, 9, 12), date(2024, 3, 1), None])
def test_constructor_clock_does_not_move_a_collected_document(
    ahrefs_date: date | None,
) -> None:
    """The whole premise: vary only the clock, get byte-identical output.

    Covered both with an explicit collection date and without one, because the
    fallback path derives its own day rather than consulting the source.
    """
    documents = {_document(clock, ahrefs_date) for clock in CLOCKS}
    assert len(documents) == 1


def test_collection_always_supplies_an_explicit_day() -> None:
    """The structural reason for the invariant above, pinned directly."""
    calls: list[tuple[str, Any]] = []

    class RecordingSource(FixtureSource):
        def domain_rating(self, target: str, *, on: Any = None) -> Any:  # type: ignore[override]
            calls.append(("domain_rating", on))
            return super().domain_rating(target, on=on)

        def backlink_stats(  # type: ignore[override]
            self, target: str, *, today: Any = None, year_ago: Any = None
        ) -> Any:
            calls.append(("backlink_stats", today))
            calls.append(("backlink_stats:year_ago", year_ago))
            return super().backlink_stats(target, today=today, year_ago=year_ago)

        def organic_metrics(self, target: str, *, on: Any = None) -> Any:  # type: ignore[override]
            calls.append(("organic_metrics", on))
            return super().organic_metrics(target, on=on)

        def homepage_url_rating(self, target: str, *, on: Any = None) -> Any:  # type: ignore[override]
            calls.append(("homepage_url_rating", on))
            return super().homepage_url_rating(target, on=on)

    result = collect(
        CLIENT,
        list(RIVALS3),
        _form(),
        source=RecordingSource(today=date(2020, 1, 1)),
        run_id="clock-scope-explicit",
        ahrefs_date=date(2026, 9, 12),
        now=NOW,
    )
    assert result.ok, result
    assert calls, "no dated source call was observed"
    # Not one dated call relied on the source's own clock, and none of them
    # received the constructor clock either.
    assert all(day is not None for _name, day in calls)
    assert all(day != date(2020, 1, 1) for _name, day in calls)


def test_preflight_gate_does_not_route_through_the_source_clock() -> None:
    """The budget gate takes the collection day, not the source's clock."""

    class ExplodingPreflight(FixtureSource):
        def preflight(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            raise AssertionError(
                "collection must not delegate the budget gate to the source"
            )

    result = collect(
        CLIENT,
        list(RIVALS3),
        _form(),
        source=ExplodingPreflight(today=date(2100, 6, 1)),
        run_id="clock-scope-preflight",
        ahrefs_date=date(2026, 9, 12),
        now=NOW,
    )
    assert result.ok, result
    assert callable(_admission.run_collect_preflight)


def test_source_descriptor_scope_is_the_result_affecting_inputs() -> None:
    """Documented scope: the clock is absent because it changes no result."""
    descriptor = source_descriptor(FixtureSource())
    assert set(descriptor) == {
        "kind",
        "case",
        "plan",
        "row_limits",
        "fixture_payload_sha256",
    }
    # A clocked source is deliberately indistinguishable here, which is only
    # sound while the invariant above holds.
    for clock in CLOCKS:
        assert source_descriptor(FixtureSource(today=clock)) == descriptor
