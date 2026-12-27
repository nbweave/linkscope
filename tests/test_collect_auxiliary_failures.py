"""Error-order and cleanup contracts for the retained auxiliary lifecycle."""

from concurrent.futures import Future
from datetime import date
from threading import Event
from types import SimpleNamespace

import pytest

from linkscope.collect.enrichment import AuxSession, enrich_collection_profiles
from linkscope.collect.models import Scratch
from tests.offline_ahrefs import block_sockets


class RecordingExecutor:
    def __init__(self):
        self.shutdown_calls = []

    def shutdown(self, **kwargs):
        self.shutdown_calls.append(kwargs)


def test_auxiliary_failure_retains_first_input_order_exception_and_joins():
    first, second, queued = Future(), Future(), Future()
    first_error, second_error = ValueError("first input"), RuntimeError("second input")
    # Completion order is deliberately opposite to acceptance order.
    second.set_exception(second_error)
    first.set_exception(first_error)
    executor, event = RecordingExecutor(), Event()
    session = AuxSession(event, executor, [("ages", first), ("structure", second), ("late", queued)])
    with block_sockets(), pytest.raises(ValueError) as caught:
        session.results()
    assert caught.value is first_error
    assert event.is_set() and queued.cancelled()
    assert executor.shutdown_calls == [{"wait": True, "cancel_futures": True}]


def test_discard_cancels_pending_and_drains_completed_base_exceptions():
    completed, queued = Future(), Future()
    completed.set_exception(KeyboardInterrupt("worker interruption"))
    executor, event = RecordingExecutor(), Event()
    session = AuxSession(event, executor, [("ages", completed), ("structure", queued)])
    with block_sockets():
        session.discard()
    assert event.is_set() and queued.cancelled()
    assert executor.shutdown_calls == [{"wait": True, "cancel_futures": True}]


def test_auxiliary_labels_merge_in_declared_order_not_completion_order():
    combined, structure = Future(), Future()
    structure.set_result(None)
    combined.set_result({"ages": {"client.example": 0}, "structure": "earlier"})
    executor, event = RecordingExecutor(), Event()
    with block_sockets():
        result = AuxSession(event, executor, [("combined", combined), ("structure", structure)]).results()
    assert result == {"ages": {"client.example": 0}, "structure": None}
    assert list(result) == ["ages", "structure"]
    assert not event.is_set()
    assert executor.shutdown_calls == [{"wait": True, "cancel_futures": True}]


def test_post_join_deadline_precedes_profile_mutation_or_fallback_work():
    events = []
    failure = TimeoutError("after join")
    profiles = [{"domain": "client.example"}]

    def results():
        events.append("join")
        return {"ages": {"client.example": 0}}

    def check(point):
        events.append(point)
        raise failure

    def forbidden(*args, **kwargs):
        raise AssertionError("mutation or fallback ran after deadline")

    with block_sockets(), pytest.raises(TimeoutError) as caught:
        enrich_collection_profiles(
            profiles, on=date(2026, 9, 12), produced_at="2026-09-12T10:00:00Z",
            ages_store=None, index_store=None, structure_in=None,
            aux_session=SimpleNamespace(results=results), scratch=Scratch(),
            transports=lambda: (None, None), lookup_age=forbidden, discover=forbidden,
            deadline=lambda: SimpleNamespace(check=check), apply_age=forbidden,
            apply_index=forbidden, structure_sources=forbidden,
        )
    assert caught.value is failure
    assert events == ["join", "collect-aux:after-join"]
    assert profiles == [{"domain": "client.example"}]
