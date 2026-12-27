"""Private process/context injection for canonical source and invocation clock."""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Iterator, Mapping

from linkscope.pipeline._run_start import RunStartError, _valid_start
from linkscope.pipeline.time_policy import deadline_expired
from linkscope.sources.base import SourceError


@dataclass(frozen=True, slots=True)
class _SessionRuntime:
    source_factory: Callable[..., Any] | None
    run_start: Mapping[str, Any] | None


_SESSION: ContextVar[_SessionRuntime | None] = ContextVar("pipeline_session_runtime", default=None)


@contextmanager
def session_runtime(*, source_factory=None, run_start=None) -> Iterator[None]:
    """Scope a RAM-only factory and an immutable validated invocation clock.

    The factory owns any secret locally; only canonical constructor controls
    reach it. Neither the factory nor its returned source is serialized.
    """
    if source_factory is not None and not callable(source_factory):
        raise TypeError("session source_factory must be callable")
    clock = None
    if run_start is not None:
        if not isinstance(run_start, Mapping) or not _valid_start(dict(run_start)):
            raise RunStartError("session invocation clock is malformed")
        copied = dict(run_start)
        now = time.time()
        if copied["started_unix"] > now or deadline_expired(copied["deadline_unix"], now=now):
            raise RunStartError("session invocation clock is not active")
        clock = MappingProxyType(copied)
    token = _SESSION.set(_SessionRuntime(source_factory, clock))
    try:
        yield
    finally:
        _SESSION.reset(token)


def active_session_clock() -> dict[str, Any] | None:
    """Return a detached copy; callers cannot mutate the original session clock."""
    active = _SESSION.get()
    return dict(active.run_start) if active is not None and active.run_start is not None else None


def active_session_source(*, exact_nonspam_row_budget=0, classification_profile=None):
    """Construct only the canonical source through the active private factory."""
    active = _SESSION.get()
    if active is None or active.source_factory is None:
        return None
    source = active.source_factory(
        exact_nonspam_row_budget=exact_nonspam_row_budget,
        classification_profile=classification_profile,
    )
    if source is None:
        raise SourceError("session source factory did not return a source")
    return source
