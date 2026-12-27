# -*- coding: utf-8 -*-
"""Deterministic worker scheduling. No sockets and no wall-clock sleeps."""

from __future__ import annotations

from threading import Barrier, Event, Lock, Thread, enumerate as active_threads

import pytest

from linkscope.pipeline.concurrency import ordered_parallel_map
from linkscope.pipeline.deadline import (
    RunDeadline,
    activate_run_deadline,
    current_deadline,
    local_deadline,
)


def test_ordered_parallel_map_preserves_input_order_and_context() -> None:
    barrier = Barrier(4)
    deadline = RunDeadline(clock=lambda: 10.0)

    def work(value: int) -> tuple[int, RunDeadline | None, str | None]:
        barrier.wait(timeout=2)
        active = current_deadline()
        return (
            value,
            None if active is None else active.run,
            None if active is None else active.local_name,
        )

    with activate_run_deadline(deadline), local_deadline("ahrefs", 140):
        rows = ordered_parallel_map(
            work,
            [3, 2, 1, 0],
            max_workers=4,
            thread_name_prefix="test-order",
        )

    assert [row[0] for row in rows] == [3, 2, 1, 0]
    assert all(row[1] is deadline for row in rows)
    assert all(row[2] == "ahrefs" for row in rows)
    assert deadline._local_started == {"ahrefs": 10.0}


def test_ordered_parallel_map_raises_lowest_input_error() -> None:
    barrier = Barrier(3)

    def work(value: int) -> int:
        barrier.wait(timeout=2)
        if value in {1, 2}:
            raise ValueError(f"failure-{value}")
        return value

    with pytest.raises(ValueError, match="failure-1"):
        ordered_parallel_map(
            work,
            [0, 1, 2],
            max_workers=3,
            thread_name_prefix="test-error-order",
        )


def test_ordered_parallel_map_caps_workers_and_leaves_no_threads() -> None:
    entered = Event()
    release = Event()
    lock = Lock()
    active = 0
    maximum = 0
    result: list[int] = []

    def work(value: int) -> int:
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 8:
                entered.set()
        assert release.wait(timeout=3)
        with lock:
            active -= 1
        return value

    def run() -> None:
        result.extend(
            ordered_parallel_map(
                work,
                range(9),
                max_workers=8,
                thread_name_prefix="test-cap-eight",
            )
        )

    coordinator = Thread(target=run, name="test-cap-coordinator")
    coordinator.start()
    assert entered.wait(timeout=3)
    with lock:
        assert active == maximum == 8
    release.set()
    coordinator.join(timeout=3)

    assert not coordinator.is_alive()
    assert result == list(range(9))
    assert not any(
        thread.name.startswith("test-cap-eight")
        for thread in active_threads()
    )
