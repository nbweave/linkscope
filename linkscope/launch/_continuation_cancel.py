"""Private cancellation scope for exact source-free child invocations."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import subprocess
from threading import Event
import time
from typing import Callable

from linkscope.launch.inputs import LaunchError, local_path


class OwnedChildStopUnconfirmed(LaunchError):
    """The exact owned process has not been confirmed stopped and reaped."""

    def __init__(self, child):
        super().__init__("Owned child stop is unconfirmed; continuation remains blocked.")
        self.child = child


_RETAINED: dict[object, set[subprocess.Popen]] = {}
_RECOVERY_BLOCKS: set[str] = set()


class _Scope:
    def __init__(self, event: Event, requested: Callable[[], bool], owner):
        self.event, self.requested = event, requested
        self.owner = str(local_path(owner)) if owner is not None else object()
        self.unconfirmed: set[subprocess.Popen] = set()

    def check(self):
        if self.unconfirmed:
            raise OwnedChildStopUnconfirmed(next(iter(self.unconfirmed)))
        if self.event.is_set() or self.requested():
            self.event.set()
            raise KeyboardInterrupt


_ACTIVE: ContextVar[_Scope | None] = ContextVar("automatic_continuation_cancel", default=None)


def active() -> bool:
    return _ACTIVE.get() is not None


def check() -> None:
    scope = _ACTIVE.get()
    if scope is not None:
        scope.check()


@contextmanager
def continuation_cancellation(event: Event, requested: Callable[[], bool], *, owner=None):
    scope = _Scope(event, requested, owner)
    token = _ACTIVE.set(scope)
    try:
        scope.check()
        try:
            yield
        except OwnedChildStopUnconfirmed:
            raise
        except BaseException:
            # An accepted cancellation also wins over a coincident child error.
            scope.check()
            raise
        scope.check()
    finally:
        _ACTIVE.reset(token)


def _reap(child: subprocess.Popen) -> None:
    """Signal only the Popen handle this invocation created, then reap it."""
    if child.poll() is None:
        try:
            child.terminate()
            child.communicate(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=1)
    else:
        child.communicate(timeout=1)


def retained_children(owner=None) -> tuple[subprocess.Popen, ...]:
    """Keep unresolved exact handles accessible after their ContextVar resets."""
    if owner is not None:
        return tuple(_RETAINED.get(str(local_path(owner)), ()))
    return tuple(child for children in _RETAINED.values() for child in children)


def reconcile_owned_children(owner=None) -> None:
    """Retry only retained handles; never discover or signal a process by PID."""
    keys = [str(local_path(owner))] if owner is not None else list(_RETAINED)
    for key in keys:
        children = _RETAINED.get(key, set())
        for child in tuple(children):
            try:
                _reap(child)
            except BaseException:
                raise OwnedChildStopUnconfirmed(child) from None
            children.remove(child)
        if not children:
            _RETAINED.pop(key, None)


def block_recovery(run: Path) -> None:
    """Latch uncertainty before disk writes; restored IO cannot reconcile it."""
    _RECOVERY_BLOCKS.add(str(local_path(run)))


def assert_reconciled(run: Path) -> None:
    """Refuse automatic recovery across durable or process-local stop failures."""
    run = local_path(run)
    if str(run) in _RECOVERY_BLOCKS or retained_children(run) or (run / "continuation-blocked.json").exists():
        raise LaunchError("Continuation is blocked pending owned-stop or publication reconciliation.")
    if (run / "session.json").exists():
        from linkscope.launch import session_protocol as protocol

        state = protocol.status(run)
        if state.get("status") == "FAILED" and str(state.get("notice", "")).startswith("Continuation blocked:"):
            raise LaunchError("Continuation is blocked pending owned-stop or publication reconciliation.")


def run_child(args: list[str], *, cwd, env, timeout: float | None):
    """Match subprocess.run's result while cancellation owns its direct child."""
    scope = _ACTIVE.get()
    if scope is None:
        raise RuntimeError("Automatic child cancellation requires an active scope.")
    scope.check()
    end = None if timeout is None else time.monotonic() + timeout
    child = subprocess.Popen(args, cwd=cwd, env=env, shell=False,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace")
    try:
        while True:
            scope.check()
            remaining = None if end is None else end - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            try:
                stdout, stderr = child.communicate(timeout=0.05 if remaining is None else min(0.05, remaining))
                scope.check()
                return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                continue
    finally:
        try:
            _reap(child)
        except BaseException:
            # Scope exit and higher wrappers must not turn a failed stop into
            # ordinary cancellation or discard the last exact owned handle.
            scope.unconfirmed.add(child)
            _RETAINED.setdefault(scope.owner, set()).add(child)
            raise OwnedChildStopUnconfirmed(child) from None
