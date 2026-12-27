"""Native phase-boundary falsifiers: journals, admission and auxiliary ownership."""

from __future__ import annotations

import socket
from datetime import date
from types import SimpleNamespace

import pytest

from linkscope.collect import engine, enrichment
from linkscope.collect.models import CollectIncompleteError, CollectSourceError, Scratch


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("live transport forbidden in collection phase tests")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(engine, "_current_deadline", lambda: None)


def _launch(**overrides: object) -> engine._CollectionLaunch:
    values = dict(
        form={}, run="phase-test", produced_at="2026-09-05T12:00:00Z",
        on=date(2026, 9, 5), year_ago=date(2025, 9, 5),
        client_host="client.example", client_input="client.example", snap={},
        sample_limit=100, top_pages_limit=25, organic_keywords_limit=25,
        country_param="us", ages_store=None, index_store=None, structure_in=None,
    )
    return engine._CollectionLaunch(**(values | overrides))


def _aux(events: list) -> SimpleNamespace:
    return SimpleNamespace(discard=lambda: events.append("discard"))


@pytest.mark.parametrize("kind", ["credentials", "incomplete", "cancelled", "missing", "empty"])
def test_subject_acceptance_preserves_failure_selection_and_discards(kind: str) -> None:
    events = []
    jobs = [engine._SubjectJob("client", "client", None, True)]
    scratch = Scratch(successful_calls=1, extra_homepage_ur_calls=2)
    primary = CollectSourceError("original credentials failure")
    if kind != "credentials":
        primary = CollectIncompleteError("client", "stats", "original failure")
    outcomes = [engine._SubjectOutcome(None, Scratch(), (), primary)]
    if kind == "cancelled":
        cancelled = CollectIncompleteError("client", "stats", "sibling cancelled")
        cancelled.__cause__ = engine._ConcurrentWorkCancelled("sibling aborted")
        outcomes.insert(0, engine._SubjectOutcome(None, Scratch(), (), cancelled))
    if kind == "missing":
        outcomes = []
    if kind == "empty":
        outcomes = [engine._SubjectOutcome({"domain": "client"}, Scratch(), ())]
        scratch.successful_calls = 0
    result = engine._accept_collection_outcomes(_launch(), jobs, outcomes, _aux(events), scratch)
    assert not result.ok
    assert result.document is None
    assert result.extra_homepage_ur_calls == 2
    assert result.error == {
        "credentials": "original credentials failure",
        "incomplete": "client stats: original failure",
        "cancelled": "client stats: original failure",
        "missing": "collection scheduler returned an incomplete subject set",
        "empty": "source returned no usable responses",
    }[kind]
    assert events == ["discard"]


def test_first_client_call_failure_never_starts_auxiliary_or_subject_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []

    def rejected(*_args: object, **_kwargs: object) -> None:
        events.append("client admission")
        raise CollectSourceError("rejected")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("work started after failed admission")

    source = SimpleNamespace(domain_rating=rejected)
    monkeypatch.setattr(enrichment, "start_aux_session", forbidden)
    monkeypatch.setattr(engine, "_collect_subjects", forbidden)
    selected = engine._SelectedSubjects(source, [("rival", "rival")], [], "client_list")
    result = engine._run_collection_subject_wave(_launch(), selected, Scratch())
    assert result.failure == engine.FAILURE_CREDENTIALS
    assert events == ["client admission"]
    assert result.call_log == [{"subject": "client.example", "call": "domain_rating"}]


def test_worker_base_exception_discards_auxiliary_before_propagating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    sentinel = KeyboardInterrupt("interrupted")

    def interrupted(*_args: object, **_kwargs: object) -> None:
        events.append("worker")
        raise sentinel

    monkeypatch.setattr(enrichment, "start_aux_session", lambda *_a, **_kw: _aux(events))
    monkeypatch.setattr(engine, "_collect_subjects", interrupted)
    selected = engine._SelectedSubjects(
        SimpleNamespace(domain_rating=lambda *_a, **_kw: object()), [], [], "client_list",
    )
    with pytest.raises(KeyboardInterrupt) as raised:
        engine._run_collection_subject_wave(_launch(), selected, Scratch())
    assert raised.value is sentinel
    assert events == ["worker", "discard"]


def test_worker_journals_commit_before_outcome_acceptance(monkeypatch: pytest.MonkeyPatch) -> None:
    events = []
    scratch = Scratch()
    journal = Scratch(successful_calls=1, call_log=[{"call": "worker"}])
    journal.partial("rival", "first detail")
    failed = engine._SubjectOutcome(None, journal, ("charge",), CollectSourceError("rejected"))
    source = SimpleNamespace(
        domain_rating=lambda *_a, **_kw: object(),
        _commit_collection_telemetry=lambda entries: events.append(tuple(entries)),
    )
    monkeypatch.setattr(enrichment, "start_aux_session", lambda *_a, **_kw: _aux(events))
    monkeypatch.setattr(engine, "_collect_subjects", lambda *_a, **_kw: [failed])
    result = engine._run_collection_subject_wave(
        _launch(), engine._SelectedSubjects(source, [], [], "client_list"), scratch,
    )
    assert events == [("charge",), "discard"]
    assert [item["call"] for item in result.call_log] == ["domain_rating", "worker"]
    assert result.diagnostics == journal.diagnostics
    assert scratch.successful_calls == 2


def test_enrichment_prefers_injected_then_parallel_without_repeated_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    profiles = [{"domain": name} for name in ("client.example", "rival.example", "third.example")]

    def joined() -> dict:
        events.append("join")
        return {"ages": {"client.example": 99, "rival.example": 5}, "structure": ["/parallel"]}

    def age(host: str, _transport: object, **_kw: object) -> int:
        events.append(host)
        return 7

    monkeypatch.setattr(engine, "lookup_domain_age", age)
    monkeypatch.setattr(engine, "discover_structure", lambda *_a: pytest.fail("duplicate structure"))
    launch = _launch(
        form={"rdap_transport": object(), "structure_transport": object()},
        ages_store={"client.example": 3},
    )
    wave = engine._AcceptedWave(profiles, SimpleNamespace(results=joined), None)
    engine._enrich_collection_profiles(launch, wave, Scratch())
    assert events == ["join", "third.example"]
    assert [profile["domain_age"]["age_years"] for profile in profiles] == [3, 5, 7]
    assert profiles[0]["site_structure"]["pages"] == [{"url": "/parallel"}]
    assert all("site_structure" not in profile for profile in profiles[1:])


def test_shared_auxiliary_transport_is_one_ordered_job(monkeypatch: pytest.MonkeyPatch) -> None:
    events = []
    shared = object()
    monkeypatch.setattr(
        enrichment, "lookup_domain_age", lambda host, *_a, **_kw: events.append(host),
    )
    monkeypatch.setattr(
        enrichment, "discover_structure", lambda host, *_a: events.append("structure:" + host),
    )
    jobs = enrichment._auxiliary_jobs(
        ["first", "second"], "client", on=date(2026, 9, 5), use_rdap=True,
        use_structure=True, rdap_transport=shared, structure_transport=shared,
    )
    assert [name for name, _function in jobs] == ["combined"]
    result = jobs[0][1]()
    assert events == ["first", "second", "structure:client"]
    assert list(result) == ["ages", "structure"]


@pytest.mark.parametrize("status", [400, 404, 401, 403, 429, 500, 502])
def test_http_failure_journal_precedes_normalization(status: int) -> None:
    from linkscope.collect import telemetry
    from linkscope.sources.base import SourceHttpError

    scratch = Scratch()
    original = SourceHttpError(status, "provider message " * 30)

    def failed() -> None:
        assert scratch.call_log == [{"subject": "client", "call": "metric"}]
        raise original

    if status in (400, 404):
        assert telemetry.fetch(scratch, "client", "metric", failed) is engine._MISSING
        assert scratch.diagnostics[0]["detail"] == f"metric: HTTP {status}"
    else:
        expected = CollectSourceError if status in (401, 403) else CollectIncompleteError
        with pytest.raises(expected) as raised:
            telemetry.fetch(scratch, "client", "metric", failed)
        assert raised.value.__cause__ is original
        assert scratch.diagnostics == []
        if status == 429:
            assert raised.value.kind == engine.FAILURE_RATE_LIMIT
    assert list(scratch.call_log[0].items()) == [
        ("subject", "client"), ("call", "metric"), ("status_code", status),
        ("units", 0), ("error", str(original)[:200]),
    ]
    assert scratch.successful_calls == 0
