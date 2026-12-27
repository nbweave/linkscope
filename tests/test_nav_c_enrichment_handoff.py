"""Pre-join ownership without changing results/deadline acceptance ordering.

Authored without execution. The worker cleanup discrimination is separately
covered by test_nav_c_auxiliary_scope's deliberately broken reference.
"""

from concurrent.futures import Future
from datetime import date
from threading import Event
from types import SimpleNamespace

import pytest

from linkscope.collect.enrichment import AuxSession, enrich_collection_profiles
from linkscope.collect.models import Scratch
from tests.offline_ahrefs import block_sockets

DAY = date(2026, 8, 17)
HOST = "client.example"


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


def forbidden(*args, **kwargs):
    raise AssertionError("unexpected fallback or profile mutation")


class Session:
    def __init__(self, events):
        self.events = events

    def discard(self):
        self.events.append("discard")

    def results(self):
        self.events.append("join")
        return {"ages": {HOST: 0}, "structure": None}


def _enrich(profiles, session, transports, **overrides):
    options = dict(
        profiles=profiles, on=DAY, produced_at="2026-08-17T00:00:00Z",
        ages_store=None, index_store=None, structure_in=None,
        aux_session=session, scratch=Scratch(), transports=transports,
        lookup_age=forbidden, discover=forbidden, deadline=forbidden,
        apply_age=forbidden, apply_index=forbidden, structure_sources=lambda: {"sitemap"},
    )
    options.update(overrides)
    return enrich_collection_profiles(**options)


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_transport_binding_failure_discards_before_propagating(error_type):
    events = []
    profiles = [{"domain": HOST}]
    primary = error_type("transport supplier failed")

    def transports():
        events.append("transports")
        raise primary

    with pytest.raises(error_type) as caught:
        _enrich(profiles, Session(events), transports)
    assert caught.value is primary
    assert events == ["transports", "discard"]
    assert profiles == [{"domain": HOST}]


def test_malformed_transport_pair_is_cleaned_up_before_join():
    events = []
    with pytest.raises(ValueError):
        _enrich([{"domain": HOST}], Session(events), lambda: (None,))
    assert events == ["discard"]


def test_empty_profiles_retains_index_error_and_cleans_up_owned_session():
    events = []
    with pytest.raises(IndexError):
        _enrich([], Session(events), forbidden)
    assert events == ["discard"]


def test_no_session_does_not_replace_the_original_binding_error():
    primary = ValueError("binding failed")

    def transports():
        raise primary

    with pytest.raises(ValueError) as caught:
        _enrich([{"domain": HOST}], None, transports)
    assert caught.value is primary


def test_results_failure_still_owns_exactly_one_shutdown():
    events = []
    primary = ValueError("worker failure")
    future = Future()
    future.set_exception(primary)
    event = Event()

    class Executor:
        def shutdown(self, **kwargs):
            events.append(("shutdown", kwargs))

    class ObservedSession(AuxSession):
        def discard(self):
            events.append("discard")
            super().discard()

    session = ObservedSession(event, Executor(), [("ages", future)])
    with pytest.raises(ValueError) as caught:
        _enrich([{"domain": HOST}], session, lambda: (None, None))
    assert caught.value is primary
    assert event.is_set()
    assert events == [("shutdown", {"wait": True, "cancel_futures": True})]


def test_success_retains_binding_join_deadline_and_application_order():
    events = []
    profiles = [{"domain": HOST}]

    def transports():
        events.append("transports")
        return object(), object()

    def deadline():
        events.append("deadline")
        return SimpleNamespace(check=events.append)

    def apply_age(profile, value, day, scratch):
        assert day == DAY
        events.append(("age", profile["domain"], value))

    def apply_index(profile, value, captured_at, scratch):
        assert captured_at == "2026-08-17T00:00:00Z"
        events.append(("index", profile["domain"], value))

    _enrich(
        profiles, Session(events), transports,
        deadline=deadline, apply_age=apply_age, apply_index=apply_index,
    )
    assert events == [
        "transports", "join", "deadline", "collect-aux:after-join",
        ("age", HOST, 0), ("index", HOST, None),
    ]
    assert profiles == [{"domain": HOST}]
