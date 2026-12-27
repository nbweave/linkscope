# -*- coding: utf-8 -*-
"""Explicit delivery of per-subject donor snapshots to a live donor-read listener.

Contract LIVE-DONOR-READS-20261004 section 3. The pipeline thread sets the
listener with ``listening``; the collection coordinator reads ``current()``
once and hands it down as a plain argument, and ``bind`` returns the offer that
subject workers receive through their closures. No subject worker reads the
ContextVar. ``bind`` and the offer never raise an ``Exception`` into
collection: a failure marks the listener ``discarded:offer_failed``.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Mapping, Sequence

OFFER_FAILED = "offer_failed"

_LISTENER: ContextVar[Any] = ContextVar("donor_read_listener", default=None)


@contextmanager
def listening(listener: Any) -> Iterator[Any]:
    """Make ``listener`` the current one for this (pipeline) thread's block."""
    token = _LISTENER.set(listener)
    try:
        yield listener
    finally:
        _LISTENER.reset(token)


def current() -> Any:
    return _LISTENER.get()


def canonical_rows(donors: Sequence[Mapping[str, Any]]) -> list[str]:
    """One canonical JSON text per donor dict, in raw order (contract 3.1)."""
    return [json.dumps(donor, sort_keys=True, ensure_ascii=False) for donor in donors]


def _discard(listener: Any) -> None:
    try:
        listener.discard(OFFER_FAILED)
    except Exception:  # noqa: BLE001 - a broken listener must not reach collection
        pass


def bind(
    listener: Any, domains: Sequence[str], abort_event: Any,
) -> Callable[[str, Sequence[Mapping[str, Any]]], None] | None:
    """Bind one subject wave; return ``offer(domain, donors)`` or None."""
    ordered = list(domains)
    try:
        offer = listener.bind_wave(list(ordered), abort_event)
    except Exception:  # noqa: BLE001 - contract 3.2: never raise into collection
        _discard(listener)
        return None
    if offer is None:
        return None

    def deliver(domain: str, donors: Sequence[Mapping[str, Any]]) -> None:
        try:
            # The snapshot is copied synchronously, before any later phase can write a donor row.
            offer(ordered.index(domain), domain, canonical_rows(donors))
        except Exception:  # noqa: BLE001 - contract 3.2: never raise into collection
            _discard(listener)

    return deliver


class ArrivalTap:
    """A listener wrapper that keeps what was offered, for the final match (contract 6.3)."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self.domains: list[str] | None = None
        self.arrivals: dict[int, tuple[str, list[str]]] = {}
        self.duplicate = False
        self.discarded: str | None = None
        self._lock = threading.Lock()

    def bind_wave(self, domains: Sequence[str], abort_event: Any) -> Any:
        with self._lock:
            if self.domains is not None:
                self.duplicate = True
            self.domains = list(domains)
        offer = self.session.bind_wave(list(domains), abort_event)
        if offer is None:
            return None

        def recorded(j: int, domain: str, rows: list[str]) -> Any:
            with self._lock:
                if j in self.arrivals:
                    self.duplicate = True
                self.arrivals[j] = (domain, list(rows))
            return offer(j, domain, rows)

        return recorded

    def discard(self, reason: str) -> None:
        with self._lock:
            if self.discarded is None:
                self.discarded = str(reason)
        self.session.discard(reason)
