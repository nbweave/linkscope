# -*- coding: utf-8 -*-
"""Small deterministic concurrency helpers for bounded internal work.

These helpers are deliberately private to the implementation.  They preserve
the caller's ContextVars in each worker, return values in input order, and
never let workers write stage artifacts.  Callers must use them only for work
whose blocking operations have bounded timeouts; arbitrary injected Python is
kept on the synchronous compatibility path.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from contextvars import ContextVar, Token
from threading import Event
from typing import Any, Callable, Iterable, Iterator, TypeVar

from linkscope.pipeline.deadline import current_deadline

_Item = TypeVar("_Item")
_Result = TypeVar("_Result")


class ConcurrentWorkCancelled(RuntimeError):
    """A sibling worker failed and no new external work may start."""


_CANCEL_EVENT: ContextVar[tuple[Event, ...]] = ContextVar(
    "pipeline_concurrent_cancel_event",
    default=(),
)


@contextmanager
def concurrent_cancellation(event: Event) -> Iterator[None]:
    """Propagate one cooperative cancellation signal into copied contexts."""
    current = _CANCEL_EVENT.get()
    token: Token[tuple[Event, ...]] = _CANCEL_EVENT.set(current + (event,))
    try:
        yield
    finally:
        _CANCEL_EVENT.reset(token)


def check_concurrent_cancellation() -> None:
    """Stop a queued/retrying worker before it starts more external work."""
    for event in _CANCEL_EVENT.get():
        if event.is_set():
            raise ConcurrentWorkCancelled("concurrent work cancelled by coordinator")


def submit_with_context(
    executor: ThreadPoolExecutor,
    function: Callable[..., _Result],
    /,
    *args: Any,
    **kwargs: Any,
) -> Future[_Result]:
    """Submit one callable with an independent copy of the caller context."""
    context = copy_context()
    return executor.submit(context.run, function, *args, **kwargs)


def ordered_parallel_map(
    function: Callable[[_Item], _Result],
    items: Iterable[_Item],
    *,
    max_workers: int,
    thread_name_prefix: str,
) -> list[_Result]:
    """Run bounded work concurrently and return results in input order.

    A fresh context copy is required for every submission: one Context cannot
    be entered by two threads, and a plain executor would lose the active run
    deadline entirely.  Futures are read in input order so exception selection
    is deterministic rather than completion-race dependent.
    """
    values = list(items)
    if not values:
        return []
    limit = max(1, min(int(max_workers), len(values)))
    if limit == 1:
        return [function(item) for item in values]

    active = current_deadline()
    if active is not None:
        active.check(f"{thread_name_prefix}:before-submit")

    local_abort = Event()
    with concurrent_cancellation(local_abort):
        executor = ThreadPoolExecutor(
            max_workers=limit,
            thread_name_prefix=thread_name_prefix,
        )
        futures: list[Future[_Result]] = []
        try:
            for item in values:
                futures.append(submit_with_context(executor, function, item))
            results = [future.result() for future in futures]
            return results
        except BaseException:
            local_abort.set()
            for future in futures:
                future.cancel()
            raise
        finally:
            # Every caller of this helper owns bounded HTTP or finite CPU work.
            # Waiting avoids background work escaping the run and touching state
            # after the coordinator has accepted or rejected its results.
            executor.shutdown(wait=True, cancel_futures=True)
