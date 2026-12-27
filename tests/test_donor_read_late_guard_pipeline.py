# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 11.9 (root seq 391, finding F4): a guard denial that a
donor worker meets after the join (its read went late at stop_at and is released while classify runs) fails the run
(FAILED with the denial as its error, or the denial raised), never SUCCESS_WITH_WARNINGS; an existing primary error
keeps precedence. Written before the fix.

The full pipeline on the recorded vendor fixture (block_sockets), the real session through its contract injection
points (linkscope.pipeline.donor_reads.DonorReadSession with fetcher_factory and clock overridden), a fake run clock.

Assumptions beyond the rules (listed in the falsifier's report): the runner builds its RunDeadline as
linkscope.pipeline.runner.RunDeadline() (replaced here with one on the fake clock, as test_donor_read_lifecycle.py does);
classify is linkscope.pipeline.runner.run_classify, looked up at call time.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from tests.donor_read_fakes import (
    CLIENT,
    DONOR_READS_NAME,
    POLICY_ID,
    RIVALS,
    WAIT,
    FakeClock,
    RecordingTransport,
    SessionRecord,
    install_spy_session,
    live_source,
    pipeline_settings,
)
from tests.offline_ahrefs import block_sockets

MARKER = "Offline test guard blocked socket.connect (late donor worker)"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


class LateGuard:
    """Every donor fetch takes the window past stop_at, then stays in flight (ignoring stop) until released; the
    first one released meets a guard denial, the rest end as a cut."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock, self.release, self.denied = clock, threading.Event(), threading.Event()
        self.lock, self.entered, self.first = threading.Lock(), threading.Event(), True

    def factory(self, *args: Any, **kwargs: Any) -> Any:
        guard = self

        class Fetcher:
            budget: Any = None
            should_stop: Any = None
            deadline_remaining: Any = None
            body_ledger: Any = None

            def fetch_page(self, url: str, chain: Any = None) -> dict[str, Any]:
                from linkscope.pagereads.fetch import DeadlineReached

                with guard.lock:
                    if not guard.entered.is_set():
                        guard.clock.advance(95.0)  # past S + 90: join() returns at stop_at with this row late
                        guard.entered.set()
                guard.release.wait(WAIT * 3)
                with guard.lock:
                    first, guard.first = guard.first, False
                if first:
                    guard.denied.set()
                    raise NetworkGuardDenied(MARKER)
                raise DeadlineReached

        return Fetcher()


def _setup(monkeypatch: pytest.MonkeyPatch, *, classify_fails: bool) -> tuple[LateGuard, SessionRecord]:
    clock = FakeClock(1000.0)
    monkeypatch.setattr(runner_module, "RunDeadline", lambda: RunDeadline(clock=clock))
    guard = LateGuard(clock)
    record = SessionRecord()
    install_spy_session(monkeypatch, record,
                        overrides=lambda original: {"fetcher_factory": guard.factory, "clock": clock})
    real = runner_module.run_classify

    def classify_releasing_the_late_worker(*args: Any, **kwargs: Any) -> Any:
        guard.release.set()
        assert guard.denied.wait(WAIT), "the late worker never met its denial"
        time.sleep(0.3)  # the session has recorded it
        if classify_fails:
            from linkscope.pipeline.stages import PipelineError

            raise PipelineError("synthetic classify failure (primary)")
        return real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_classify", classify_releasing_the_late_worker)
    return guard, record


def _run(tmp: Path) -> Any:
    try:
        return run_pipeline(CLIENT, list(RIVALS), pipeline_settings(POLICY_ID), outdir=tmp,
                            source=live_source(RecordingTransport()), run_id="ldr-late", stop_after="classify")
    except NetworkGuardDenied as denial:
        return denial


def test_a_guard_denial_after_the_join_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard, record = _setup(monkeypatch, classify_fails=False)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.entered.is_set() and guard.denied.is_set(), "the recipe did not run (no late donor read)"
    if isinstance(result, NetworkGuardDenied):
        assert MARKER in str(result)
        return
    assert result.status is ResultStatus.FAILED, (result.status, result.error)
    assert result.error and ("NetworkGuardDenied" in result.error or MARKER in result.error), result.error
    assert not (tmp_path / DONOR_READS_NAME).exists() or "guard" not in (tmp_path / DONOR_READS_NAME).read_text()


def test_an_existing_primary_error_keeps_precedence_over_a_late_denial(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    guard, _record = _setup(monkeypatch, classify_fails=True)
    try:
        result = _run(tmp_path)
    finally:
        guard.release.set()
    assert guard.denied.is_set()
    assert not isinstance(result, BaseException), result
    assert result.status is ResultStatus.FAILED
    assert result.error and "synthetic classify failure" in result.error, result.error
