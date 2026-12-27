# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004, section 11.1 (parser process ownership), with REAL parser
children and no network. Written from the contract before the fix.

A session reads a page through its default reader (dom_reading.read_whole_document, the real
`python -I linkscope/pagereads/evidence.py --worker` child) on a document html5lib needs well over 10 s for, so the child
is still running when the test cancels, closes or ends the window. The fetcher is the fake transport of
tests/donor_read_session_fakes.py (no socket). The test itself finds children through /proc only to observe
them; the code under test may not (test (e)).

Assumptions beyond the contract's names (listed in the falsifier's report):
- A session built with reader=None reads with the real read_whole_document and owns the parser children of its own
  reads (no extra wiring by the caller).
- The owned runner creates its child through `subprocess.Popen` looked up on the subprocess module at call time (as
  subprocess.run does today), so a test can record and gate the launch by replacing subprocess.Popen.
- The child's command line still starts [sys.executable, "-I", <linkscope/pagereads/evidence.py>, "--worker"].
"""

from __future__ import annotations

import ast
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    call_with_timeout,
    dr,
    eligible_donors,
    plan,
    snapshot,
)

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = (ROOT / "linkscope" / "pagereads" / "evidence.py").resolve()
WORKER = [sys.executable, "-I", str(EVIDENCE), "--worker"]
C0 = 1000.0
CLIENT, RIVAL = "client.example", "rival.example"
# ~180 KB that html5lib's formatting-element reconstruction takes > 10 s on (measured 10.0 s at the 10 s limit),
# with a small, flat memory footprint: the child is reliably alive for seconds.
SLOW_DOC = (b"<!DOCTYPE html><html><head><meta charset=utf-8></head><body>"
            + "".join("<b class=a{0}><i class=b{0}><u class=c{0}>t".format(i) for i in range(4000)).encode()
            + b"</body></html>")
SEE_S = 15.0  # every wait for a child to appear or go ends within this


# ---- observing children (test side only) ---------------------------------------------------------------------------


def _argv(pid: int) -> list[bytes]:
    return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")


def _ppid_state(pid: int) -> tuple[int, str]:
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    fields = stat.rsplit(")", 1)[1].split()
    return int(fields[1]), fields[0]


def parser_children() -> set[int]:
    """Live (not zombie) children of this process running the parser command."""
    me, prefix, found = os.getpid(), [os.fsencode(a) for a in WORKER], set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid, state = _ppid_state(int(entry.name))
            if ppid == me and state != "Z" and _argv(int(entry.name))[:len(prefix)] == prefix:
                found.add(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue
    return found


def alive(pid: int) -> bool:
    try:
        return _ppid_state(pid)[1] != "Z"
    except (OSError, ValueError, IndexError):
        return False


def wait_new_child(known: set[int]) -> int:
    ends = time.monotonic() + SEE_S
    while time.monotonic() < ends:
        new = parser_children() - known
        if new:
            assert len(new) == 1, new
            return new.pop()
        time.sleep(0.02)
    pytest.fail("the session's parser child never started")


def wait_dead(pid: int, within: float) -> bool:
    ends = time.monotonic() + within
    while time.monotonic() < ends:
        if not alive(pid):
            return True
        time.sleep(0.02)
    return not alive(pid)


def reaped(pid: int) -> bool:
    """True when pid is no longer a child to wait for (someone already reaped it)."""
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    return False


@pytest.fixture
def unrelated() -> Any:
    """A child of the test process itself, running the same parser command, blocked on its stdin."""
    proc = subprocess.Popen([*WORKER, str(1 << 30), "120"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    ends = time.monotonic() + SEE_S
    while proc.pid not in parser_children() and time.monotonic() < ends:  # exec'd, so it matches the command
        time.sleep(0.02)
    assert proc.pid in parser_children()
    yield proc
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)
    if proc.stdin is not None:
        proc.stdin.close()


@pytest.fixture
def popens(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[Any]]:
    """Every subprocess.Popen made while the test runs (the session's parser launches among them)."""
    made: list[subprocess.Popen[Any]] = []
    real = subprocess.Popen

    class Recorded(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return made


# ---- a session reading the slow document with its own (default) reader ---------------------------------------------


class Reading:
    def __init__(self, clock: FakeClock, domain: str = CLIENT, prefix: str = "own") -> None:
        from linkscope.pipeline.deadline import RunDeadline

        self.clock, self.domain = clock, domain
        self.book = Book(clock, threads=1, default_body=SLOW_DOC)
        self.deadline = RunDeadline(duration=300.0, clock=clock)
        self.session = dr().DonorReadSession(
            plan().POLICY, deadline=self.deadline, reserve_s=30.0, approved_subjects=[domain],
            fetcher_factory=self.book.fetcher_factory, reader=None, executor_factory=self.book.executor_factory,
            clock=clock)
        self.donors = eligible_donors(prefix, 1)
        self.child: int | None = None

    def start(self) -> int:
        known = parser_children()
        self.session.start()
        offer = self.session.bind_wave([self.domain], threading.Event())
        assert offer is not None
        offer(0, self.domain, snapshot(self.donors))
        self.child = wait_new_child(known)
        return self.child

    def finish(self) -> None:
        """Bounded teardown whatever the code did: cancel, close, and make sure our parse child is gone."""
        try:
            self.session.cancel("test_teardown")
            call_with_timeout(self.session.close, "close()", timeout=40.0)
        finally:
            if self.child is not None and alive(self.child):
                os.kill(self.child, signal.SIGKILL)  # test cleanup of a child the code left running


def trigger(reading: Reading, how: str) -> None:
    if how == "cancel":
        reading.session.cancel("collect_failed")
        assert call_with_timeout(reading.session.join, "join()") is None
    elif how == "close":
        call_with_timeout(reading.session.close, "close()", timeout=40.0)
    else:  # the window ends: past stop_at = S + 90 (and past today's join slack, so today's join returns too)
        reading.clock.set(C0 + 90.0 + 11.0)
        call_with_timeout(reading.session.join, "join()")
        call_with_timeout(reading.session.close, "close()", timeout=40.0)


# ---- (a) an unrelated child running the same command survives ------------------------------------------------------


@pytest.mark.parametrize("how", ["cancel", "close", "window_end"])
def test_an_unrelated_child_running_the_parser_command_survives(unrelated: Any, how: str) -> None:
    reading = Reading(FakeClock(C0))
    try:
        reading.start()
        trigger(reading, how)
        if how != "close":
            call_with_timeout(reading.session.close, "close()", timeout=40.0)
        time.sleep(0.3)
        assert unrelated.poll() is None and alive(unrelated.pid), \
            f"the session signalled a process it did not create (returncode {unrelated.returncode})"
    finally:
        reading.finish()


# ---- (b) another session's parser is never signalled ---------------------------------------------------------------


def test_cancelling_one_session_never_signals_another_sessions_parser() -> None:
    first, second = Reading(FakeClock(C0), CLIENT, "a"), Reading(FakeClock(C0), RIVAL, "b")
    try:
        mine = first.start()
        theirs = second.start()
        first.session.cancel("collect_failed")
        assert call_with_timeout(first.session.join, "join()") is None
        assert wait_dead(mine, 5.0), "the cancelled session's own parser is still running"
        time.sleep(0.5)
        assert alive(theirs), "cancelling session A killed session B's in-flight parser"
    finally:
        first.finish()
        second.finish()


# ---- (c) only the session's own Popen is killed and reaped ---------------------------------------------------------


@pytest.mark.parametrize("how", ["cancel", "close", "window_end"])
def test_the_sessions_own_parser_is_killed_and_reaped(popens: list[subprocess.Popen[Any]], how: str) -> None:
    reading = Reading(FakeClock(C0))
    try:
        mine = reading.start()
        trigger(reading, how)
        if how != "close":
            call_with_timeout(reading.session.close, "close()", timeout=40.0)
        assert wait_dead(mine, 2.0), "the session's own parser outlived close()"
        owned = [p for p in popens if p.pid == mine]
        assert owned, "the session's parser was not made through subprocess.Popen"
        ends = time.monotonic() + 2.0
        while owned[0].returncode is None and time.monotonic() < ends:
            time.sleep(0.02)
        assert owned[0].returncode == -signal.SIGKILL, owned[0].returncode
        assert reaped(mine), "the session's parser was left a zombie"
    finally:
        reading.finish()


# ---- (d) a cancel racing a launch leaves no live child -------------------------------------------------------------


def test_a_cancel_racing_a_parser_launch_leaves_no_live_child(monkeypatch: pytest.MonkeyPatch) -> None:
    gate, entered = threading.Event(), threading.Event()
    made: list[subprocess.Popen[Any]] = []
    real = subprocess.Popen

    class Gated(real):  # type: ignore[misc, valid-type]
        """A slow launch: a parser spawn waits for the test's gate before the process exists."""

        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            if "--worker" in [str(a) for a in args]:
                entered.set()
                gate.wait(10.0)
            super().__init__(args, *rest, **kwargs)
            made.append(self)

    monkeypatch.setattr(subprocess, "Popen", Gated)
    reading = Reading(FakeClock(C0))
    known = parser_children()
    try:
        reading.session.start()
        offer = reading.session.bind_wave([CLIENT], threading.Event())
        assert offer is not None
        offer(0, CLIENT, snapshot(reading.donors))
        assert entered.wait(SEE_S), "the parser launch never began"
        canceller = threading.Thread(target=reading.session.cancel, args=("collect_failed",), daemon=True)
        canceller.start()
        time.sleep(0.3)  # the cancel is in flight (or blocked on the owner's lock) while the launch is held
        gate.set()
        canceller.join(10.0)
        assert not canceller.is_alive(), "cancel() did not return"
        time.sleep(1.0)
        live = parser_children() - known
        assert live == set(), f"a parser child launched across the cancel is still running: {live}"
        assert all(p.returncode is not None for p in made), [p.returncode for p in made]
    finally:
        gate.set()
        for pid in parser_children() - known:
            reading.child = pid
        reading.finish()


# ---- (e) structural: no /proc scan, no signal to a process not from its own Popen ----------------------------------

OWNED_MODULES = sorted((ROOT / "linkscope" / "pagereads").glob("*.py")) + [ROOT / "linkscope" / "pipeline" / "donor_reads.py"]


def _offences(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            text = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
            if "/proc" in text:
                found.append(f"{path.name}:{node.lineno} names /proc")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                "kill", "killpg", "pidfd_send_signal") and isinstance(node.func.value, ast.Name) \
                and node.func.value.id == "os":
            target = node.args[0] if node.args else None
            from_popen = isinstance(target, ast.Attribute) and target.attr == "pid"
            if node.func.attr != "kill" or not from_popen:
                found.append(f"{path.name}:{node.lineno} os.{node.func.attr} on a pid not taken from a Popen")
    return found


def test_no_owner_module_scans_proc_or_signals_a_pid_it_did_not_spawn() -> None:
    assert len(OWNED_MODULES) >= 4
    offences = [o for path in OWNED_MODULES for o in _offences(path)]
    assert offences == []


# ---- (f) a closed owner spawns nothing: a read reaching its parse after cancel/close/window end ---------------------


@pytest.mark.parametrize("how", ["cancel", "close", "window_end"])
def test_no_parser_is_launched_by_a_read_reaching_its_parse_after_the_owner_closed(
        monkeypatch: pytest.MonkeyPatch, popens: list[subprocess.Popen[Any]], how: str) -> None:
    from tests.donor_read_session_fakes import EXECUTOR_PREFIX, comment, field, html

    monkeypatch.setattr(dr(), "CLOSE_WAIT_S", 1.0)  # close() returns while the gated read is still held
    reading = Reading(FakeClock(C0))
    reading.book.default_body = html(comment("https://client.example/services"))  # a quick, admissible parse
    holding, go = threading.Event(), threading.Event()

    def hold(_number: int, _fetcher: Any) -> None:  # the fetch is done; the read reaches its parse only after `go`
        holding.set()
        go.wait(20.0)

    reading.book.on_fetched = hold
    session = reading.session
    try:
        session.start()
        offer = session.bind_wave([CLIENT], threading.Event())
        assert offer is not None
        offer(0, CLIENT, snapshot(reading.donors))
        assert holding.wait(SEE_S), "the read never reached its fetch"
        result: Any = None
        if how == "cancel":
            session.cancel("collect_failed")
        elif how == "close":
            call_with_timeout(session.close, "close()", timeout=40.0)
        else:
            reading.clock.set(C0 + 90.0 + 11.0)  # past stop_at (and past today's join slack)
            result = call_with_timeout(session.join, "join()")
        launched_before = [p for p in popens if "--worker" in [str(a) for a in p.args]]
        go.set()  # the read thread now goes on to its parse
        ends = time.monotonic() + 20.0
        while [t for t in threading.enumerate() if t.name.startswith(EXECUTOR_PREFIX) and t.is_alive()] \
                and time.monotonic() < ends:
            time.sleep(0.02)
        launched = [p for p in popens if "--worker" in [str(a) for a in p.args]]
        if how != "window_end":
            result = call_with_timeout(session.join, "join()")
        assert launched_before == [] and launched == [], \
            f"a parser was launched after {how}() returned: {[p.pid for p in launched]}"
        if result is not None:
            assert [field(r, "outcome") for r in field(result, "rows")] != ["read_whole"], field(result, "rows")
    finally:
        go.set()
        reading.finish()


# ---- (g) no parser after a stop that is not a cancel: the wave's abort, another row's read error -------------------


@pytest.mark.parametrize("stop", ["wave_abort", "read_error"])
def test_no_parser_starts_for_a_fetch_completing_after_a_non_cancel_stop(popens: list[subprocess.Popen[Any]],
                                                                         stop: str) -> None:
    from tests.donor_read_session_fakes import Page, comment, eligible_donors, field, html

    reading = Reading(FakeClock(C0))
    book = reading.book
    book.default_body = html(comment("https://client.example/services"))  # a quick, admissible parse
    donors = eligible_donors("stop", 2)
    failing = donors[1]["url_from"]
    if stop == "read_error":
        book.threads = 2  # the failing row runs beside the held one
        book.pages[failing] = Page(raises=RuntimeError("a fetcher bug"))
    else:
        donors = donors[:1]
    holding, go = threading.Event(), threading.Event()

    def hold(number: int, _fetcher: Any) -> None:  # the held fetch has its bytes; it returns only after `go`
        if book.entered[number] == failing:
            holding.wait(SEE_S)  # the failing row raises only once the other row is held with its bytes
            return
        holding.set()
        go.wait(20.0)

    book.on_fetched = hold
    session, abort = reading.session, threading.Event()
    try:
        session.start()
        offer = session.bind_wave([CLIENT], abort)
        assert offer is not None
        offer(0, CLIENT, snapshot(donors))
        assert holding.wait(SEE_S), "the held fetch never started"
        if stop == "wave_abort":
            abort.set()
        ends = time.monotonic() + SEE_S
        while not session.should_stop() and time.monotonic() < ends:  # the read error (or abort) is recorded
            time.sleep(0.02)
        assert session.should_stop(), "the stop was never observed by the session"
        go.set()  # the held fetch completes now
        ends = time.monotonic() + 20.0
        errored = 1 if stop == "read_error" else 0  # the row that raised keeps no outcome (the session is discarded)
        while session.accounting()["in_flight"] > errored and time.monotonic() < ends:  # the held row is settled
            time.sleep(0.02)
        assert session.accounting()["in_flight"] == errored, session.accounting()
        result = call_with_timeout(session.join, "join()")
        launched = [p for p in popens if "--worker" in [str(a) for a in p.args]]
        assert launched == [], f"a parser started after the {stop}: {[p.pid for p in launched]}"
        if result is not None:
            assert "read_whole" not in [field(r, "outcome") for r in field(result, "rows")], field(result, "rows")
    finally:
        go.set()
        reading.finish()
