# -*- coding: utf-8 -*-
"""Monotonic optional run deadlines and bounded source-operation deadlines.

Ordinary fresh runs have no global expiry. Explicit finite controls remain
cooperative: the runner and adapters check them between stages and calls.
Arbitrary injected Python code cannot be pre-empted safely; if it returns after
a finite deadline, the runner rejects its result and removes that artifact.
"""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from threading import Lock as _Lock
from typing import Callable, Iterator

from linkscope.pipeline.time_policy import remaining_deadline

GLOBAL_DEADLINE_SECONDS = 300.0


class DeadlineExceeded(TimeoutError):
    """A cooperative global or source wall-clock budget has expired."""

    def __init__(self, scope: str, point: str, *, global_expired: bool) -> None:
        self.scope = scope
        self.point = point
        self.global_expired = global_expired
        super().__init__(f"{scope} deadline exceeded at {point}")


@dataclass(slots=True)
class RunDeadline:
    """One monotonic global deadline with lazily started shared local budgets."""

    duration: float | None = None
    clock: Callable[[], float] = field(default_factory=lambda: time.monotonic)
    started_at: float = field(init=False)
    started_unix: float = field(init=False)
    _local_started: dict[str, float] = field(default_factory=dict, init=False)
    _local_lock: _Lock = field(
        default_factory=_Lock,
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if self.duration is not None:
            if isinstance(self.duration, bool):
                raise ValueError("run duration must be finite or None")
            self.duration = float(self.duration)
            if not math.isfinite(self.duration):
                raise ValueError("run duration must be finite or None")
            self.duration = max(0.0, self.duration)
        # Capture the invocation, not the completion time of any stage. The
        # durable handoff clock uses this exact value across processes.
        self.started_unix = time.time()
        self.started_at = self.clock()

    @property
    def deadline_at(self) -> float:
        return math.inf if self.duration is None else self.started_at + self.duration

    def constrain_to_unix(self, deadline_unix: float | None) -> None:
        """Clip a resumed process to persisted expiry; never extend its budget."""
        remaining = remaining_deadline(deadline_unix)
        if deadline_unix is None:
            return
        now = self.clock()
        constrained = max(0.0, now - self.started_at) + remaining
        self.duration = constrained if self.duration is None else min(self.duration, constrained)

    def start_local(self, name: str) -> None:
        self._local_start(name, self.clock())

    def _local_start(self, name: str, now: float) -> float:
        """Return one shared start instant even when workers race to use it."""
        with self._local_lock:
            return self._local_started.setdefault(name, now)

    def remaining(
        self,
        *,
        local_name: str | None = None,
        local_duration: float | None = None,
    ) -> float:
        """Return the smaller remaining global/local wall-clock allowance."""
        now = self.clock()
        left = self.deadline_at - now
        if local_name is not None and local_duration is not None:
            local_started = self._local_start(local_name, now)
            local_left = (
                local_started
                + max(0.0, float(local_duration))
                - now
            )
            left = min(left, local_left)
        return max(0.0, left)

    def check(
        self,
        point: str,
        *,
        local_name: str | None = None,
        local_duration: float | None = None,
    ) -> None:
        """Raise with enough scope information for callers to map the failure."""
        now = self.clock()
        if now >= self.deadline_at:
            raise DeadlineExceeded("run", point, global_expired=True)
        if local_name is None or local_duration is None:
            return
        local_started = self._local_start(local_name, now)
        if now >= local_started + max(
            0.0, float(local_duration)
        ):
            raise DeadlineExceeded(local_name, point, global_expired=False)


@dataclass(frozen=True, slots=True)
class ActiveDeadline:
    """The current run deadline plus an optional shared source budget."""

    run: RunDeadline
    local_name: str | None = None
    local_duration: float | None = None

    def check(self, point: str) -> None:
        self.run.check(
            point,
            local_name=self.local_name,
            local_duration=self.local_duration,
        )

    def remaining(self) -> float:
        return self.run.remaining(
            local_name=self.local_name,
            local_duration=self.local_duration,
        )


_CURRENT: ContextVar[ActiveDeadline | None] = ContextVar(
    "pipeline_deadline", default=None
)


def current_deadline() -> ActiveDeadline | None:
    """Return the deadline visible to the current execution context."""
    return _CURRENT.get()


@contextmanager
def activate_run_deadline(deadline: RunDeadline) -> Iterator[None]:
    """Make a run deadline visible to stages and injected HTTP adapters."""
    token: Token[ActiveDeadline | None] = _CURRENT.set(ActiveDeadline(deadline))
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def local_deadline(name: str, seconds: float) -> Iterator[None]:
    """Select a named local budget shared for the rest of the active run."""
    active = _CURRENT.get()
    if active is None:
        yield
        return
    active.run.start_local(name)
    token: Token[ActiveDeadline | None] = _CURRENT.set(
        ActiveDeadline(active.run, name, float(seconds))
    )
    try:
        yield
    finally:
        _CURRENT.reset(token)
