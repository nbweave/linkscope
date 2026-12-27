"""Failure-path coverage for the bounded concurrency helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread, enumerate as active_threads

import pytest

from linkscope.pipeline.concurrency import (
    ConcurrentWorkCancelled,
    check_concurrent_cancellation,
    concurrent_cancellation,
    ordered_parallel_map,
    submit_with_context,
)


def test_submit_with_context_propagates_and_resets_cancellation_context() -> None:
    event = Event()

    def check() -> str:
        check_concurrent_cancellation()
        return "not cancelled"

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-context") as executor:
        with concurrent_cancellation(event):
            event.set()
            future = submit_with_context(executor, check)
            with pytest.raises(ConcurrentWorkCancelled):
                future.result()

        # A new submission after the context exits must not inherit its token.
        assert submit_with_context(executor, check).result() == "not cancelled"


def test_ordered_parallel_map_zero_workers_is_serial_and_ordered() -> None:
    calls: list[int] = []
    thread_names: list[str] = []

    def work(value: int) -> int:
        calls.append(value)
        thread_names.append(current_thread().name)
        return value * 2

    assert ordered_parallel_map(
        work,
        [3, 1, 2],
        max_workers=0,
        thread_name_prefix="test-zero-workers",
    ) == [6, 2, 4]
    assert calls == [3, 1, 2]
    assert thread_names == [current_thread().name] * 3


def test_ordered_parallel_map_waits_for_started_peer_and_cleans_executor() -> None:
    peer_started = Event()
    release_peer = Event()
    peer_finished = Event()

    def work(value: int) -> int:
        if value == 0:
            assert peer_started.wait(timeout=2)
            release_peer.set()
            raise ValueError("first failure")
        if value == 1:
            peer_started.set()
            assert release_peer.wait(timeout=2)
            peer_finished.set()
        return value

    with pytest.raises(ValueError, match="first failure"):
        ordered_parallel_map(
            work,
            [0, 1, 2],
            max_workers=2,
            thread_name_prefix="test-failure-cleanup",
        )

    assert peer_finished.is_set()
    assert not any(
        thread.name.startswith("test-failure-cleanup")
        for thread in active_threads()
    )
