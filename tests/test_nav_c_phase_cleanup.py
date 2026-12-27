"""Phase-entry regressions for auxiliary cleanup. Authored, not executed."""

from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from linkscope.collect import _exact, _wave, enrichment, telemetry
from linkscope.collect.models import (
    CollectIncompleteError, CollectSourceError, Scratch, _AcceptedWave,
    _AuxiliaryInputs, _SubjectInputs, _SubjectOutcome,
)
from linkscope.modules.collect import collect
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled, ordered_parallel_map
from linkscope.sources.base import DomainRating, MetricSource, SourceHttpError
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 8, 17)
PAST = date(2025, 8, 17)
CLIENT, RIVAL = "client.example", "rival-a.example"


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


class Session:
    def __init__(self, events):
        self.events = events
        self.discards = 0
        self.joins = 0

    def discard(self):
        self.discards += 1
        self.events.append("discard")

    def results(self):
        self.joins += 1
        self.events.append("join")
        return {}


def _wave_case(monkeypatch, session, *, point=None, error=None, outcome_errors=()):
    events = session.events

    def mark(name):
        events.append(name)
        if point == name:
            raise error

    def barrier(target, *, on):
        mark("barrier")
        return DomainRating(target, on, 42.0)

    def start(*args, **kwargs):
        mark("start")
        return session

    def commit(entries):
        mark("commit:" + entries[0])

    def work(source, jobs, **kwargs):
        mark("scheduler")
        assert jobs[0].preloaded_domain_rating.domain_rating == 42.0
        outcomes = []
        for index, job in enumerate(jobs):
            worker = Scratch(
                call_log=[{"subject": job.domain, "call": "worker"}],
                successful_calls=1,
            )
            failure = outcome_errors[index] if index < len(outcome_errors) else None
            outcomes.append(_SubjectOutcome(
                None if failure else {"domain": job.domain}, worker, (job.domain,), failure,
            ))
        return outcomes

    def merge(target, worker):
        mark("merge:" + worker.call_log[0]["subject"])
        telemetry.merge_scratch(target, worker)

    def deadline():
        mark("accept")
        return None

    monkeypatch.setattr(enrichment, "start_aux_session", start)
    scratch = Scratch()
    result = _wave.run_collection_subject_wave(
        SimpleNamespace(domain_rating=barrier, _commit_collection_telemetry=commit),
        (CLIENT, CLIENT), [(RIVAL, RIVAL)], "client_list",
        _SubjectInputs(DAY, PAST, "us", 5, 2, 3), "nav-c-wave", scratch,
        auxiliary_inputs=lambda: _AuxiliaryInputs(None, None, None, None),
        fetch=telemetry.fetch, collect=work, current_deadline=deadline, merge_journal=merge,
    )
    return result, scratch


@pytest.mark.parametrize("point", ["scheduler", "merge:" + CLIENT, "commit:" + CLIENT, "accept"])
@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_wave_cleans_every_exception_after_auxiliary_start(monkeypatch, point, error_type):
    session = Session([])
    primary = error_type("phase failure")
    with pytest.raises(error_type) as caught:
        _wave_case(monkeypatch, session, point=point, error=primary)
    assert caught.value is primary
    assert session.discards == 1 and session.joins == 0
    assert session.events[:3] == ["barrier", "start", "scheduler"]
    assert session.events[-2:] == [point, "discard"]


def test_wave_handoff_retains_input_order_without_eager_join(monkeypatch):
    session = Session([])
    result, scratch = _wave_case(monkeypatch, session)
    assert isinstance(result, _AcceptedWave)
    assert result.aux_session is session
    assert result.profiles == [{"domain": CLIENT}, {"domain": RIVAL}]
    assert session.events == [
        "barrier", "start", "scheduler", "merge:" + CLIENT, "commit:" + CLIENT,
        "merge:" + RIVAL, "commit:" + RIVAL, "accept",
    ]
    assert scratch.call_log == [
        {"subject": CLIENT, "call": "domain_rating"},
        {"subject": CLIENT, "call": "worker"},
        {"subject": RIVAL, "call": "worker"},
    ]
    assert scratch.successful_calls == 3
    assert session.discards == session.joins == 0


def test_client_barrier_failure_still_starts_no_auxiliary_work(monkeypatch):
    session = Session([])
    result, scratch = _wave_case(
        monkeypatch, session, point="barrier", error=SourceHttpError(401, "rejected"),
    )
    assert result.document is None and result.failure == "credentials"
    assert session.events == ["barrier"]
    assert session.discards == session.joins == 0
    assert len(scratch.call_log) == 1


def test_typed_failure_retains_non_cancellation_precedence_and_one_discard(monkeypatch):
    cancelled = CollectIncompleteError(CLIENT, "domain_rating", "cancelled")
    cancelled.__cause__ = ConcurrentWorkCancelled("sibling stopped")
    primary = CollectSourceError("rival credentials rejected")
    session = Session([])
    result, _ = _wave_case(monkeypatch, session, outcome_errors=(cancelled, primary))
    assert result.document is None
    assert result.failure == "credentials" and result.error == str(primary)
    assert session.discards == 1 and session.joins == 0


@pytest.mark.parametrize("error_type", [ValueError, KeyboardInterrupt])
def test_exact_admission_hook_failure_discards_accepted_auxiliary_session(error_type):
    primary = error_type("budget capability failed")

    class BrokenCapability(FixtureSource):
        @property
        def exact_nonspam_row_budget(self):
            raise primary

    source = BrokenCapability("healthy", today=DAY)
    session = Session([])
    bindings = _exact._ExactBindings(
        fetch=telemetry.fetch,
        validate=lambda evidence, domain, profile: evidence,
        merge_journal=telemetry.merge_scratch,
        default_implementation=lambda: MetricSource.exact_non_spam_refdomains,
        parallel_map=ordered_parallel_map,
    )
    with pytest.raises(error_type) as caught:
        _exact.run_exact_nonspam_phase(
            source, [{"domain": CLIENT}], on=DAY, year_ago=PAST, scratch=Scratch(),
            commit_telemetry=None, aux_session=session, run_id="nav-c-exact", bindings=bindings,
        )
    assert caught.value is primary
    assert session.discards == 1 and session.joins == 0
    assert source._cache == {}


def _settings():
    return {
        "geography": {"country_code": "US", "price_geo": "tier1"},
        "currency": "USD", "vertical": "standard", "horizon_months": 12, "monotonicity": True,
    }


def test_public_collect_discards_when_source_telemetry_commit_raises(monkeypatch):
    primary = RuntimeError("telemetry sink failed")
    session = Session([])

    class CapturingFixture(FixtureSource):
        @contextmanager
        def _capture_collection_telemetry(self):
            yield ["observed request"]

        def _commit_collection_telemetry(self, entries):
            assert entries == ("observed request",)
            raise primary

    monkeypatch.setattr(enrichment, "start_aux_session", lambda *a, **k: session)
    with pytest.raises(RuntimeError) as caught:
        collect(
            CLIENT, (RIVAL, "rival-b.example", "rival-c.example"), _settings(),
            source=CapturingFixture("healthy", today=DAY), ahrefs_date=DAY,
            now=datetime(2026, 8, 17, tzinfo=timezone.utc), run_id="nav-c-public-cleanup",
        )
    assert caught.value is primary
    assert session.discards == 1 and session.joins == 0


def test_public_collect_success_equivalent_with_pass_through_guard(monkeypatch):
    def run():
        return collect(
            CLIENT, (RIVAL, "rival-b.example", "rival-c.example"), _settings(),
            source=FixtureSource("healthy", today=DAY), ahrefs_date=DAY,
            now=datetime(2026, 8, 17, tzinfo=timezone.utc), run_id="nav-c-equivalence",
        )

    @contextmanager
    def pass_through(session):
        yield

    expected = run()
    monkeypatch.setattr(enrichment, "discard_aux_on_failure", pass_through)
    actual = run()
    assert expected.document is not None
    assert actual.document == expected.document
    assert actual.call_log == expected.call_log
    assert actual.diagnostics == expected.diagnostics
    assert actual.status == expected.status
