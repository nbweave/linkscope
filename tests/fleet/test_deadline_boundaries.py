# -*- coding: utf-8 -*-
"""Focused boundary tests for the run deadline and page-check session."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.page_session import PageCheckSession
from linkscope.pipeline.settings import PipelineSettings


class Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_run_deadline_remaining_uses_global_budget_with_injected_clock() -> None:
    clock = Clock(10.0)
    deadline = RunDeadline(duration=5.0, clock=clock)

    clock.now = 12.25

    assert deadline.remaining() == 2.75


def test_run_deadline_remaining_clamps_expired_global_budget_to_zero() -> None:
    clock = Clock(10.0)
    deadline = RunDeadline(duration=5.0, clock=clock)

    clock.now = 15.001

    assert deadline.remaining() == 0.0


class FakeEvent:
    def __init__(self) -> None:
        self.set_calls = 0

    def set(self) -> None:
        self.set_calls += 1


class FakeFuture:
    def __init__(self) -> None:
        self.cancel_calls = 0

    def cancel(self) -> bool:
        self.cancel_calls += 1
        return True

    def done(self) -> bool:
        return False

    def cancelled(self) -> bool:
        return True


class FakeExecutor:
    def __init__(self) -> None:
        self.shutdown_calls = 0

    def shutdown(self, **_kwargs: Any) -> None:
        self.shutdown_calls += 1


def test_page_check_session_start_is_once_and_close_consumes_owned_fakes() -> None:
    created: dict[str, Any] = {
        "executors": [],
        "events": [],
        "submissions": [],
    }
    future = FakeFuture()

    def executor_factory(**kwargs: Any) -> FakeExecutor:
        executor = FakeExecutor()
        created["executors"].append((executor, kwargs))
        return executor

    def event_factory() -> FakeEvent:
        event = FakeEvent()
        created["events"].append(event)
        return event

    def submit_with_context(*args: Any, **kwargs: Any) -> FakeFuture:
        created["submissions"].append((args, kwargs))
        return future

    session = PageCheckSession(
        deadline=RunDeadline(clock=Clock()),
        executor_factory=executor_factory,
        event_factory=event_factory,
        cancellation_context=lambda _event: nullcontext(),
        submit_with_context=submit_with_context,
        maybe_check_pages=lambda *_args: None,
    )
    raw = {"schema_version": "1.0"}
    cfg = PipelineSettings(geo="tier1", vertical="standard")

    session.start(raw, cfg)
    session.start(raw, cfg)
    session.close()

    assert len(created["executors"]) == 1
    assert len(created["events"]) == 1
    assert len(created["submissions"]) == 1
    executor, kwargs = created["executors"][0]
    assert kwargs == {
        "max_workers": 1,
        "thread_name_prefix": "pipeline-page-session",
    }
    assert created["events"][0].set_calls == 1
    assert future.cancel_calls == 1
    assert executor.shutdown_calls == 1


def test_page_check_session_close_before_start_is_a_noop() -> None:
    calls: list[str] = []

    session = PageCheckSession(
        deadline=RunDeadline(clock=Clock()),
        executor_factory=lambda **_kwargs: calls.append("executor"),
        event_factory=lambda: calls.append("event"),
        cancellation_context=lambda _event: nullcontext(),
        submit_with_context=lambda *_args, **_kwargs: calls.append("submit"),
        maybe_check_pages=lambda *_args: None,
    )

    session.close()
    session.close()

    assert calls == []


def test_page_check_session_result_or_run_falls_back_with_raw_cfg_and_tariffs() -> None:
    calls: list[tuple[Any, Any, Any]] = []
    sentinel: list[dict[str, Any]] = [{"url": "https://example.test/"}]

    def maybe_check_pages(raw: Any, cfg: Any, tariffs: Any) -> list[dict[str, Any]]:
        calls.append((raw, cfg, tariffs))
        return sentinel

    session = PageCheckSession(
        deadline=RunDeadline(clock=Clock()),
        executor_factory=lambda **_kwargs: None,
        event_factory=lambda: None,
        cancellation_context=lambda _event: nullcontext(),
        submit_with_context=lambda *_args, **_kwargs: None,
        maybe_check_pages=maybe_check_pages,
    )
    raw = {"client": {"domain": "example.test"}}
    cfg = PipelineSettings(geo="tier1", vertical="standard")
    tariffs = {"currency": "USD", "total": 123.0}

    result = session.result_or_run(raw, cfg, tariffs)

    assert result is sentinel
    assert calls == [(raw, cfg, tariffs)]
