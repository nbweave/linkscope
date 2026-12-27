"""Fixture-only regressions; execute locally under the existing socket guard."""

import threading
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from linkscope.budget.units import RowLimits
from linkscope.sources import fixture
from linkscope.sources.base import is_historical_date
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets


@pytest.mark.parametrize("row_cap", [None, 3])
@pytest.mark.parametrize(
    ("limit", "uncapped", "capped"),
    [(-2, 0, 0), (-1, 0, 0), (0, 0, 0), (1, 1, 1),
     (3, 3, 3), (4, 4, 3), (5, 4, 3), (None, 4, 3)],
)
def test_dofollow_limits_use_the_fixture_row_boundary(
    row_cap, limit, uncapped, capped,
):
    source = FixtureSource(row_limits=RowLimits(dofollow_backlinks=4))
    # A small fake plan exercises the same cap boundary without large fixtures.
    source._plan = SimpleNamespace(row_cap=row_cap)
    source._cache["all-backlinks"] = {
        "backlinks": [{"is_dofollow": True}, {"is_dofollow": False},
                      {"is_dofollow": True}, {"is_dofollow": False}],
    }
    with block_sockets():
        result = source.dofollow_sample("https://www.client.example/", limit=limit)
    expected = uncapped if row_cap is None else capped
    assert result.target == "client.example"
    assert result.sampled == result.total == expected
    assert result.dofollow + result.nofollow == result.total
    assert result.requested_limit == (4 if limit is None else limit)
    assert result.partial is False
    if expected == 0:
        assert result.dofollow_share is None
        assert result.formatted == "0%/0%"
    # Parsing and slicing must not mutate the cached provider response.
    assert len(source._cache["all-backlinks"]["backlinks"]) == 4


@pytest.mark.parametrize(
    ("age_days", "past_links", "past_domains"),
    [(179, 1200, 180), (180, 900, 140), (181, 900, 140), (365, 900, 140)],
)
def test_configured_fixture_today_controls_snapshot_selection(
    monkeypatch, age_days, past_links, past_domains,
):
    pivot = date(2026, 9, 12)
    seen = []

    def controlled_history(value, *, today=None):
        seen.append(today)
        # A different wall clock exposes accidental dependence on invocation date.
        return is_historical_date(value, today=today or date(2040, 1, 1))

    monkeypatch.setattr(fixture, "is_historical_date", controlled_history)
    source = FixtureSource(today=pivot)
    past = pivot - timedelta(days=age_days)
    with block_sockets():
        pair = source.backlink_stats("client.example", year_ago=past)
    assert seen == [pivot]
    assert pair.today.on == pivot
    assert pair.year_ago.on == past
    assert pair.today.live == 1200
    assert pair.year_ago.live == past_links
    assert pair.year_ago.live_refdomains == past_domains


def test_explicit_call_day_is_the_pivot_without_a_constructor_clock(monkeypatch):
    """With no constructor clock, the per-call day is still the pivot.

    This supersedes the candidate assertion that an unconfigured source lets the
    predicate fall back to its own default. Falling back discards a day the
    caller supplied, which is the same defect as pivoting on a stale
    constructor clock: here a year-ago end only one day back would be judged
    historical against an unrelated clock and served the year-ago payload.
    """
    seen = []

    def controlled_history(value, *, today=None):
        seen.append(today)
        return is_historical_date(value, today=today or date(2040, 1, 1))

    monkeypatch.setattr(fixture, "is_historical_date", controlled_history)
    with block_sockets():
        pair = FixtureSource().backlink_stats(
            "client.example", today=date(2026, 9, 12),
            year_ago=date(2026, 9, 11),
        )
    assert seen == [date(2026, 9, 12)]
    # One day back is not historical, so the current payload is correct here.
    assert pair.year_ago.live == 1200
    assert pair.links_growth == 0


def test_missing_historical_fixture_retains_current_payload_fallback(monkeypatch):
    original = fixture.load_fixture
    calls = []

    def load(case, name):
        calls.append(name)
        if name == "backlinks-stats-year-ago":
            raise FileNotFoundError(name)
        return original(case, name)

    monkeypatch.setattr(fixture, "load_fixture", load)
    with block_sockets():
        source = FixtureSource(today=date(2026, 9, 12))
        for _ in range(2):
            pair = source.backlink_stats("client.example")
            assert pair.today.live == pair.year_ago.live == 1200
            assert pair.links_growth == 0
            assert not pair.year_ago.partial
    # The absent historical payload is not negatively cached: the current
    # payload is served from cache while the missing one is retried, so a
    # fixture added later is picked up without rebuilding the source.
    assert calls == [
        "backlinks-stats", "backlinks-stats-year-ago", "backlinks-stats-year-ago",
    ]


@pytest.mark.parametrize(
    ("constructor_clock", "call_day"),
    [
        (date(2020, 1, 1), date(2026, 9, 12)),
        (date(2100, 6, 1), date(2026, 9, 12)),
        (date(2026, 9, 12), date(2020, 1, 1)),
        (None, date(2026, 9, 12)),
        (date(2026, 9, 12), None),
    ],
)
def test_snapshot_pivot_follows_the_day_the_records_are_stamped_with(
    monkeypatch, constructor_clock, call_day,
):
    """A per-call date overrides the constructor clock, for both at once.

    Selecting the snapshot against the constructor clock while stamping the
    records with the per-call day reported a year-ago end that silently equalled
    the current one, so growth collapsed to zero while the record still claimed
    two different dates.
    """
    seen = []
    original = fixture.load_fixture

    def load(case, name):
        seen.append(name)
        return original(case, name)

    monkeypatch.setattr(fixture, "load_fixture", load)
    source = FixtureSource(today=constructor_clock)
    with block_sockets():
        pair = source.backlink_stats("client.example", today=call_day)

    effective = call_day or constructor_clock or date.today()
    assert pair.today.on == effective
    assert pair.year_ago.on == effective - timedelta(days=365)
    # The year-ago end is the historical payload, not a copy of the current one.
    assert (pair.today.live, pair.year_ago.live) == (1200, 900)
    assert (pair.today.live_refdomains, pair.year_ago.live_refdomains) == (180, 140)
    assert pair.links_growth == 300
    assert pair.domains_growth == 40
    assert "backlinks-stats-year-ago" in seen


def test_snapshot_pivot_is_the_effective_day_not_the_stored_clock(monkeypatch):
    """The pivot handed to the predicate is the day the records carry."""
    seen = []

    def recording(on, *, today=None):
        seen.append((on, today))
        return False

    monkeypatch.setattr(fixture, "is_historical_date", recording)
    source = FixtureSource(today=date(2020, 1, 1))
    with block_sockets():
        source.backlink_stats("client.example", today=date(2026, 9, 12))
    assert seen == [(date(2025, 9, 12), date(2026, 9, 12))]


def test_one_argument_stats_payload_override_still_works(monkeypatch):
    """The private selection seam keeps its historical one-argument arity.

    A subclass that overrides it with a single positional argument, as every
    version of this class has allowed, must keep working and must receive the
    effective per-call day through the base implementation.
    """
    seen = []

    class LegacyOverride(FixtureSource):
        def _stats_payload(self, on):
            seen.append(on)
            return super()._stats_payload(on)

    source = LegacyOverride(today=date(2020, 1, 1))
    with block_sockets():
        pair = source.backlink_stats("client.example", today=date(2026, 9, 12))
    assert seen == [date(2025, 9, 12)]
    # Delegating through super() gets the effective day, not the stored clock.
    assert (pair.today.live, pair.year_ago.live) == (1200, 900)
    assert pair.links_growth == 300


def test_one_argument_stats_payload_instance_patch_still_intercepts():
    """An instance-level one-argument patch intercepts the whole selection."""
    source = FixtureSource(today=date(2026, 9, 12))
    source._stats_payload = lambda on: {
        "metrics": {"live": 7, "live_refdomains": 3}
    }
    with block_sockets():
        pair = source.backlink_stats("client.example")
    assert (pair.year_ago.live, pair.year_ago.live_refdomains) == (7, 3)
    assert pair.today.live == 1200


def test_stats_payload_signature_stays_single_argument():
    """Machine-checked, so the arity is a contract and not a claim."""
    import inspect

    parameters = list(
        inspect.signature(FixtureSource._stats_payload).parameters.values()
    )
    assert [p.name for p in parameters] == ["self", "on"]
    assert all(
        p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in parameters
    )


def test_direct_stats_payload_call_still_uses_the_stored_clock():
    """Outside a backlink_stats call the seam behaves exactly as before."""
    historical = FixtureSource(today=date(2026, 9, 12))._stats_payload(
        date(2020, 1, 1)
    )
    current = FixtureSource(today=date(2026, 9, 12))._stats_payload(
        date(2026, 9, 11)
    )
    assert historical["metrics"]["live"] == 900
    assert current["metrics"]["live"] == 1200


# 2026-01-01 is more than 180 days before 2026-09-12 and fewer than 180 days
# before 2026-02-01, so the two calls must reach opposite conclusions.
_PIVOT_PAST = date(2026, 1, 1)
_PIVOT_CASES = {
    "historical": (date(2026, 9, 12), 900),
    "current": (date(2026, 2, 1), 1200),
}


class _WitnessesThePivotScope(FixtureSource):
    """Pins every parallel call inside the seam and records what it saw there.

    Three mechanisms, all load-bearing.

    The ``published`` barrier runs after the base has published its scope entry
    and before the base reads it, so every call has written before any reads.
    The ``consumed`` barrier runs after the read, so no call can leave the scope
    -- and so no save-and-restore carrier can put a previous value back --
    until every call has read. Without the second barrier a carrier that
    restores on exit repairs itself under this interleaving and the tests pass
    against a broken implementation; that was observed, not assumed.

    The ``witness`` is what stops the whole instrument passing vacuously. The
    barriers bracket a call, not the read, so asserting only on the returned
    numbers leaves the tests resting on an unasserted assumption that the base
    still reads the carrier here. If a later change stopped routing through this
    seam, both barriers would go unreached, the threads would run unsynchronised
    and the numbers would still come out right. That was measured: with the
    override bypassed, both topologies matched their expectations, and so did
    they against a deliberately thread-shared carrier. Recording the live entry
    while every call is provably inside its scope checks the mechanism instead
    of a downstream value that can coincidentally agree.

    The witness deliberately pins the mechanism, not only the behaviour, so it
    also fails for a carrier that is behaviourally sound but built differently,
    such as a per-instance attribute in the separate-sources topology. That is
    the intended trade: this isolation has been implemented wrongly twice, and
    an author replacing the carrier should have to restate the isolation
    argument rather than inherit a green test.
    """

    published: Any = None
    consumed: Any = None
    witness: Any = None

    def _stats_payload(self, on):
        cls = type(self)
        cls.published.wait(timeout=10)
        cls.witness[threading.current_thread().name] = fixture._STATS_PIVOT.get()
        payload = super()._stats_payload(on)
        cls.consumed.wait(timeout=10)
        return payload


def _parallel_year_ago(source_for):
    """Run one backlink_stats per case in parallel, all inside one guard.

    ``block_sockets`` saves and restores module globals with no nesting guard,
    so entering it from two threads at once can leave ``socket.socket`` bound to
    the guard's rejecting function for the rest of the process. It is therefore
    entered once here on the main thread and never inside a worker.
    """
    parties = len(_PIVOT_CASES)
    _WitnessesThePivotScope.published = threading.Barrier(parties)
    _WitnessesThePivotScope.consumed = threading.Barrier(parties)
    _WitnessesThePivotScope.witness = {}
    observed: dict[str, int] = {}
    errors: list[BaseException] = []

    def collect_pair(name, call_day):
        try:
            pair = source_for(name).backlink_stats(
                "client.example", today=call_day, year_ago=_PIVOT_PAST
            )
            observed[name] = pair.year_ago.live
        except BaseException as exc:  # pragma: no cover - surfaced by caller
            errors.append(exc)
            _WitnessesThePivotScope.published.abort()
            _WitnessesThePivotScope.consumed.abort()

    # Daemon threads: if a worker ever wedged outside a bounded barrier wait,
    # join would time out and the test would fail, but a non-daemon thread would
    # then block interpreter exit and hang the run instead of reporting red.
    threads = [
        threading.Thread(
            target=collect_pair, args=(name, day), name=name, daemon=True
        )
        for name, (day, _expected) in _PIVOT_CASES.items()
    ]
    with block_sockets():
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    assert not errors, errors
    # Every call traversed the seam, and each saw its own owner and day while
    # every other call's scope was simultaneously live.
    assert _WitnessesThePivotScope.witness == {
        name: (source_for(name), day)
        for name, (day, _expected) in _PIVOT_CASES.items()
    }, _WitnessesThePivotScope.witness
    return observed


def _expected_year_ago():
    return {name: expected for name, (_day, expected) in _PIVOT_CASES.items()}


def test_concurrent_separate_sources_do_not_share_a_pivot():
    """Distinct sources in parallel threads keep their own effective day."""
    sources = {
        name: _WitnessesThePivotScope(today=date(2020, 1, 1))
        for name in _PIVOT_CASES
    }
    assert _parallel_year_ago(sources.__getitem__) == _expected_year_ago()


def test_concurrent_calls_on_one_shared_source_do_not_share_a_pivot():
    """The realistic case: a single source used by two threads at once.

    A per-instance carrier would pass the separate-sources test above while
    being broken here, so this is the case that pins cross-thread isolation.
    """
    shared = _WitnessesThePivotScope(today=date(2020, 1, 1))
    assert _parallel_year_ago(lambda _name: shared) == _expected_year_ago()


def test_nested_call_on_another_source_keeps_its_own_clock():
    """An in-flight call must not lend its day to a different source."""
    older = FixtureSource(today=date(2020, 1, 1))
    newer = FixtureSource(today=date(2026, 9, 12))
    with block_sockets():
        standalone = older._stats_payload(date(2025, 9, 12))["metrics"]["live"]
        newer._stats_payload = lambda on: older._stats_payload(on)
        nested = newer.backlink_stats("client.example").year_ago.live
    # 2025-09-12 is not historical against 2020-01-01, so both must be current.
    assert standalone == 1200
    assert nested == 1200


def test_pivot_is_released_when_an_override_raises():
    source = FixtureSource(today=date(2026, 9, 12))

    def explode(_on):
        raise RuntimeError("override failed")

    source._stats_payload = explode
    with block_sockets():
        with pytest.raises(RuntimeError, match="override failed"):
            source.backlink_stats("client.example")
    assert fixture._STATS_PIVOT.get() is None


def test_nested_call_on_the_same_source_restores_the_outer_pivot():
    outer = FixtureSource(today=date(2026, 9, 12))
    inner = FixtureSource(today=date(2026, 2, 1))
    seen = []

    def patched(on):
        inner.backlink_stats("client.example", year_ago=_PIVOT_PAST)
        seen.append(fixture._STATS_PIVOT.get())
        return FixtureSource._stats_payload(outer, on)

    outer._stats_payload = patched
    with block_sockets():
        pair = outer.backlink_stats("client.example", year_ago=_PIVOT_PAST)
    assert seen == [(outer, date(2026, 9, 12))]
    assert pair.year_ago.live == 900
    assert fixture._STATS_PIVOT.get() is None


def test_fixture_payload_cache_is_not_aliased_to_loader_or_caller(monkeypatch):
    # Note for the parallel tests above: they drive _payload from two threads
    # against an unsynchronised self._cache. That is benign only because the
    # cached load is idempotent and a dict setitem is atomic, which this test
    # pins for the single-threaded case.
    """A caller mutating a payload must not poison the cache or the loader."""
    payload = {"backlinks": [{"is_dofollow": True}, {"is_dofollow": False}]}
    calls = []

    def load(case, name):
        calls.append((case, name))
        return payload

    monkeypatch.setattr(fixture, "load_fixture", load)
    source = FixtureSource()
    first = source._payload("all-backlinks")
    first["backlinks"][0]["is_dofollow"] = "mutated-by-caller"
    payload["backlinks"][1]["is_dofollow"] = "mutated-by-loader"
    second = source._payload("all-backlinks")
    assert second["backlinks"] == [{"is_dofollow": True}, {"is_dofollow": False}]
    assert calls == [("healthy", "all-backlinks")]
