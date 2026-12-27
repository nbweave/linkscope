"""Original invocation metadata cannot drift with a later process phase."""

from __future__ import annotations

import time

import pytest

from linkscope.pipeline._admission import _constrain_active_clock
from linkscope.pipeline.deadline import DeadlineExceeded, RunDeadline


def test_unbounded_phase_preserves_original_metadata_and_local_budget(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(time, "time", lambda: 2200.0)
    deadline = RunDeadline(clock=lambda: now[0])
    deadline.start_local("source")
    original_monotonic = deadline.started_at
    now[0] += 10
    original = {"version": "2.0.0", "invocation_id": "a" * 32,
                "started_unix": 1000.0, "deadline_unix": None}
    _constrain_active_clock(deadline, original, "collection")
    assert deadline.started_unix == original["started_unix"]
    assert deadline.started_at == original_monotonic
    assert deadline.duration is None
    assert deadline.remaining(local_name="source", local_duration=140) == 130
    assert original["started_unix"] == 1000.0


def test_legacy_phase_metadata_does_not_extend_finite_budget(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(time, "time", lambda: 1200.0)
    deadline = RunDeadline(duration=25, clock=lambda: now[0])
    original_monotonic = deadline.started_at
    now[0] += 10
    original = {"version": "1.0.0", "invocation_id": "a" * 32,
                "started_unix": 1000.0, "deadline_unix": 1300.0}
    _constrain_active_clock(deadline, original, "resume")
    assert deadline.started_unix == 1000.0
    assert deadline.started_at == original_monotonic
    assert deadline.remaining() == 15


def test_expired_legacy_phase_still_refuses(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1300.0)
    deadline = RunDeadline(clock=lambda: 100.0)
    with pytest.raises(DeadlineExceeded):
        _constrain_active_clock(deadline, {"started_unix": 1000.0, "deadline_unix": 1300.0}, "resume")
