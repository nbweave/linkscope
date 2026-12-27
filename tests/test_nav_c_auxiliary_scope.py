"""Auxiliary handoff ownership, including a discriminating broken reference.

Authored without execution. Event-based workers are finite and always joined;
no elapsed-time or completion-order assumption is used as an oracle.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from linkscope.collect.enrichment import AuxSession, discard_aux_on_failure
from tests.offline_ahrefs import block_sockets


class RecordingSession:
    def __init__(self, cleanup_error=None):
        self.discards = 0
        self.cleanup_error = cleanup_error

    def discard(self):
        self.discards += 1
        if self.cleanup_error is not None:
            raise self.cleanup_error


@pytest.fixture(autouse=True)
def _offline():
    with block_sockets():
        yield


def test_success_hands_the_same_session_forward_without_discard():
    session = RecordingSession()
    with discard_aux_on_failure(session):
        assert session.discards == 0
    assert session.discards == 0
    with discard_aux_on_failure(None):
        pass


@pytest.mark.parametrize("error_type", [ValueError, RuntimeError, KeyboardInterrupt, SystemExit])
def test_exception_identity_and_cleanup_once(error_type):
    session = RecordingSession()
    error = error_type("primary phase failure")
    with pytest.raises(error_type) as caught:
        with discard_aux_on_failure(session):
            raise error
    assert caught.value is error
    assert session.discards == 1


@pytest.mark.parametrize("cleanup_type", [RuntimeError, KeyboardInterrupt])
def test_secondary_cleanup_failure_does_not_replace_primary(cleanup_type):
    session = RecordingSession(cleanup_type("cleanup failure"))
    primary = ValueError("original failure")
    with pytest.raises(ValueError) as caught:
        with discard_aux_on_failure(session):
            raise primary
    assert caught.value is primary
    assert session.discards == 1


def _assert_worker_cancelled_and_joined(guard):
    abort, entered, finished = Event(), Event(), Event()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nav-c-aux")

    def bounded_worker():
        entered.set()
        try:
            if not abort.wait(3):
                raise AssertionError("test worker cancellation timed out")
            return {"client.example": None}
        finally:
            finished.set()

    future = executor.submit(bounded_worker)
    session = AuxSession(abort, executor, [("ages", future)])
    primary = ValueError("coordinator failure")
    try:
        assert entered.wait(3), "test worker never started"
        with pytest.raises(ValueError) as caught:
            with guard(session):
                raise primary
        assert caught.value is primary
        # Check before test teardown: cleanup there cannot make the oracle pass.
        assert abort.is_set(), "auxiliary cancellation missing"
        assert future.done(), "auxiliary worker escaped the phase"
        assert finished.is_set()
        assert future.result() == {"client.example": None}
    finally:
        session.discard()


def test_real_pending_worker_is_joined_before_failure_escapes():
    _assert_worker_cancelled_and_joined(discard_aux_on_failure)


@contextmanager
def _broken_no_cleanup(session):
    """Mutant: propagate the phase error while leaking the active worker."""
    yield


def test_worker_oracle_rejects_the_no_cleanup_mutant():
    # The primary ValueError alone is insufficient: both implementations raise
    # it. The mutant fails specifically on cancellation before teardown.
    with pytest.raises(AssertionError, match="auxiliary cancellation missing"):
        _assert_worker_cancelled_and_joined(_broken_no_cleanup)
